"""Exclusive execution rights for long-running runtime and planning work.

These runtimes can perform irreversible external actions. Celery may deliver
the same message more than once, and API callers can also race inline work,
so checking the run status is not enough. One renewable PostgreSQL row lease is
the authoritative fence for every execution; it does not pin a database
connection for the duration of long-running provider work.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from collections.abc import Awaitable, Callable, Iterable
from typing import AsyncIterator

from sqlalchemy import delete, text

from packages.core.constants.execution import (
    ExecutionClaimKind,
    SCHEDULED_JOB_SKILL_GENERATION_RECHECK_SECONDS,
    SCHEDULED_RUN_EXECUTION_RECHECK_SECONDS,
)
from packages.core.models.base import generate_ulid
from packages.core.models.execution_claim import RuntimeExecutionClaim


WORKFLOW_RUN_EXECUTION_LEASE_TTL_SECONDS = 660
AGENT_TASK_EXECUTION_LEASE_TTL_SECONDS = 1860
AGENT_TASK_EXECUTION_RECHECK_SECONDS = (
    AGENT_TASK_EXECUTION_LEASE_TTL_SECONDS + 5
)
TASK_PLAN_EXECUTION_LEASE_TTL_SECONDS = 1110
TASK_PLAN_EXECUTION_RECHECK_SECONDS = TASK_PLAN_EXECUTION_LEASE_TTL_SECONDS + 5
SCHEDULED_RUN_EXECUTION_LEASE_TTL_SECONDS = (
    SCHEDULED_RUN_EXECUTION_RECHECK_SECONDS - 5
)
SCHEDULED_JOB_SKILL_GENERATION_LEASE_TTL_SECONDS = (
    SCHEDULED_JOB_SKILL_GENERATION_RECHECK_SECONDS - 5
)
_WORKFLOW_RUN_EXECUTION_HEARTBEAT_SECONDS = 30
_WORKFLOW_RUN_EXECUTION_RENEWAL_RETRY_SECONDS = 2
_WORKFLOW_RUN_EXECUTION_RENEWAL_TIMEOUT_SECONDS = 10
# A renewal that cannot reach PostgreSQL is not a lost lease: the durable row
# keeps fencing every other owner until its own expiry. The owner keeps
# retrying until its last *confirmed* expiry minus this margin, which absorbs
# clock skew and the in-flight fenced commit. Counting failed attempts instead
# turned a five-second database blip into a lost 25-minute workflow step.
_EXECUTION_LEASE_SAFETY_MARGIN_SECONDS = 60
# Session marker: lease statements bypass the business admission gate.
DATABASE_LEASE_CONTROL_INFO_KEY = "database_lease_control"
logger = logging.getLogger(__name__)


def execution_lease_safety_margin(lease_ttl_seconds: float) -> float:
    """Seconds before a confirmed expiry at which an owner stops trusting it."""

    return min(
        float(_EXECUTION_LEASE_SAFETY_MARGIN_SECONDS),
        max(0.0, float(lease_ttl_seconds) / 4),
    )

CLAIM_GRANTED = "granted"
CLAIM_HELD = "claim_held_by_live_execution"


class WorkflowRunExecutionClaimLost(RuntimeError):
    """The current runner can no longer prove exclusive execution rights."""


class AgentTaskExecutionClaimLost(RuntimeError):
    """The current Task runner can no longer prove exclusive execution rights."""


class TaskPlanExecutionClaimLost(RuntimeError):
    """The current Planner can no longer prove exclusive planning rights."""


class ScheduledRunExecutionClaimLost(RuntimeError):
    """The scheduled occurrence can no longer prove exclusive execution rights."""


class ScheduledJobSkillGenerationClaimLost(RuntimeError):
    """The scheduled Skill generator lost its revision-scoped claim."""


@dataclass(frozen=True)
class ExecutionClaimPolicy:
    kind: ExecutionClaimKind
    lease_ttl_seconds: int
    resource_label: str
    lost_error_type: type[RuntimeError]


class ExecutionClaimPolicyFactory:
    """Resolve one shared claim policy from the runtime kind enum."""

    @staticmethod
    def create(kind: ExecutionClaimKind) -> ExecutionClaimPolicy:
        return {
            ExecutionClaimKind.WORKFLOW_RUN: ExecutionClaimPolicy(
                kind=kind,
                lease_ttl_seconds=WORKFLOW_RUN_EXECUTION_LEASE_TTL_SECONDS,
                resource_label="Workflow run",
                lost_error_type=WorkflowRunExecutionClaimLost,
            ),
            ExecutionClaimKind.AGENT_TASK: ExecutionClaimPolicy(
                kind=kind,
                lease_ttl_seconds=AGENT_TASK_EXECUTION_LEASE_TTL_SECONDS,
                resource_label="Agent task",
                lost_error_type=AgentTaskExecutionClaimLost,
            ),
            ExecutionClaimKind.TASK_PLAN: ExecutionClaimPolicy(
                kind=kind,
                lease_ttl_seconds=TASK_PLAN_EXECUTION_LEASE_TTL_SECONDS,
                resource_label="Task planning",
                lost_error_type=TaskPlanExecutionClaimLost,
            ),
            ExecutionClaimKind.SCHEDULED_RUN: ExecutionClaimPolicy(
                kind=kind,
                lease_ttl_seconds=SCHEDULED_RUN_EXECUTION_LEASE_TTL_SECONDS,
                resource_label="Scheduled run",
                lost_error_type=ScheduledRunExecutionClaimLost,
            ),
            ExecutionClaimKind.SCHEDULED_JOB_SKILL: ExecutionClaimPolicy(
                kind=kind,
                lease_ttl_seconds=(
                    SCHEDULED_JOB_SKILL_GENERATION_LEASE_TTL_SECONDS
                ),
                resource_label="Scheduled Job Skill generation",
                lost_error_type=ScheduledJobSkillGenerationClaimLost,
            ),
        }[kind]


@dataclass(frozen=True)
class WorkflowRunExecutionClaim:
    run_id: str
    token: str
    granted: bool
    reason: str
    lost: asyncio.Event
    terminal_committed: asyncio.Event
    lost_error_type: type[RuntimeError] = WorkflowRunExecutionClaimLost
    resource_label: str = "Execution"
    claim_key: str = ""
    handoff: asyncio.Event | None = None

    def __bool__(self) -> bool:
        return self.granted

    def retain_for_handoff(self) -> str:
        """Keep this lease row on exit so exactly one successor can adopt it.

        The row keeps fencing other owners until it expires. A successor that
        presents this token swaps it atomically for its own; if none arrives
        (for example the broker dropped the delivery), the expired row is what
        the recovery sweep finds again.
        """

        if self.handoff is None or not self.claim_key:
            raise RuntimeError("This execution claim cannot be handed off")
        self.handoff.set()
        return self.token

    def raise_if_lost(self) -> None:
        """Fence a durable commit or external-effect boundary."""
        if self.lost.is_set() and not self.terminal_committed.is_set():
            raise self.lost_error_type(
                f"{self.resource_label} {self.run_id} lost its execution claim"
            )

    def mark_terminal_committed(self) -> None:
        """Close the fenced business boundary after its terminal commit."""

        self.terminal_committed.set()

    async def fence_for_commit(self, db) -> None:
        """Lock and validate this token inside the business transaction."""

        self.raise_if_lost()
        if not self.claim_key:
            # Test/legacy claims created without a durable key retain the
            # in-memory guard. Every production renewable claim has a key.
            return
        current = (await db.execute(
            _FENCE_POSTGRES_CLAIM,
            {
                "claim_key": self.claim_key,
                "claim_token": self.token,
            },
        )).scalar_one_or_none()
        if current is None:
            self.lost.set()
            self.raise_if_lost()


async def commit_fenced_execution_boundary(
    commit: Callable[[], Awaitable[None]],
    *,
    before_commit: Callable[[], None] | None = None,
    after_commit: Callable[[], None] | None = None,
    execution_claim: WorkflowRunExecutionClaim | None = None,
    session=None,
) -> None:
    """Commit one claimed boundary without an ambiguous cancellation window.

    Claim heartbeats deliberately keep cancelling an owner after its lease is
    lost.  A PostgreSQL COMMIT can nevertheless have reached the server before
    that cancellation is delivered to the awaiting coroutine.  Run the commit
    in its own task and shield it until its result is known; only then close the
    in-memory claim fence.  Repeated cancellation remains poisoned everywhere
    except this exact durability boundary.
    """

    if before_commit is not None:
        before_commit()
    if execution_claim is not None:
        if session is None:
            raise ValueError("execution claim fencing requires its business session")
        await execution_claim.fence_for_commit(session)
    commit_task = asyncio.ensure_future(commit())
    owner_task = asyncio.current_task()
    while not commit_task.done():
        try:
            await asyncio.shield(commit_task)
        except asyncio.CancelledError:
            # The heartbeat may cancel repeatedly until after_commit closes the
            # fence.  Keep resolving only this already-started COMMIT.
            if owner_task is not None:
                owner_task.uncancel()
            continue
    commit_task.result()
    if after_commit is not None:
        after_commit()


def _claim(
    run_id: str,
    token: str,
    *,
    granted: bool,
    reason: str,
    lost: asyncio.Event | None = None,
    terminal_committed: asyncio.Event | None = None,
    lost_error_type: type[RuntimeError] = WorkflowRunExecutionClaimLost,
    resource_label: str = "Execution",
    claim_key: str = "",
    handoff: asyncio.Event | None = None,
) -> WorkflowRunExecutionClaim:
    return WorkflowRunExecutionClaim(
        run_id=run_id,
        token=token,
        granted=granted,
        reason=reason,
        lost=lost or asyncio.Event(),
        terminal_committed=terminal_committed or asyncio.Event(),
        lost_error_type=lost_error_type,
        resource_label=resource_label,
        claim_key=claim_key,
        handoff=handoff,
    )


_ACQUIRE_POSTGRES_CLAIM = text("""
    INSERT INTO runtime_execution_claims (
        claim_key,
        claim_token,
        expires_at,
        created_at,
        updated_at
    )
    VALUES (
        :claim_key,
        :claim_token,
        CURRENT_TIMESTAMP
            + CAST(:ttl_seconds AS DOUBLE PRECISION) * INTERVAL '1 second',
        CURRENT_TIMESTAMP,
        CURRENT_TIMESTAMP
    )
    ON CONFLICT (claim_key) DO UPDATE
    SET
        claim_token = EXCLUDED.claim_token,
        expires_at = EXCLUDED.expires_at,
        updated_at = CURRENT_TIMESTAMP
    WHERE runtime_execution_claims.expires_at <= CURRENT_TIMESTAMP
       OR runtime_execution_claims.claim_token = EXCLUDED.claim_token
    RETURNING claim_token
""")

_EXTEND_POSTGRES_CLAIM = text("""
    UPDATE runtime_execution_claims
    SET
        expires_at = CURRENT_TIMESTAMP
            + CAST(:ttl_seconds AS DOUBLE PRECISION) * INTERVAL '1 second',
        updated_at = CURRENT_TIMESTAMP
    WHERE claim_key = :claim_key
      AND claim_token = :claim_token
      AND expires_at > CURRENT_TIMESTAMP
    RETURNING claim_token
""")

_TAKE_OVER_EXPIRED_POSTGRES_CLAIM = text("""
    UPDATE runtime_execution_claims
    SET claim_token = :claim_token,
        expires_at = CURRENT_TIMESTAMP
            + CAST(:ttl_seconds AS DOUBLE PRECISION) * INTERVAL '1 second',
        updated_at = CURRENT_TIMESTAMP
    WHERE claim_key = :claim_key
      AND claim_token = :expired_claim_token
      AND expires_at <= CURRENT_TIMESTAMP
    RETURNING claim_token
""")

_ADOPT_POSTGRES_CLAIM = text("""
    UPDATE runtime_execution_claims
    SET claim_token = :claim_token,
        expires_at = CURRENT_TIMESTAMP
            + CAST(:ttl_seconds AS DOUBLE PRECISION) * INTERVAL '1 second',
        updated_at = CURRENT_TIMESTAMP
    WHERE claim_key = :claim_key
      AND claim_token = :handoff_claim_token
    RETURNING claim_token
""")

_RELEASE_POSTGRES_CLAIM = text("""
    DELETE FROM runtime_execution_claims
    WHERE claim_key = :claim_key
      AND claim_token = :claim_token
    RETURNING claim_token
""")

_FENCE_POSTGRES_CLAIM = text("""
    SELECT claim_token
    FROM runtime_execution_claims
    WHERE claim_key = :claim_key
      AND claim_token = :claim_token
      AND expires_at > CURRENT_TIMESTAMP
    FOR UPDATE
""")

_LIVE_POSTGRES_CLAIM = text("""
    SELECT claim_token
    FROM runtime_execution_claims
    WHERE claim_key = :claim_key
      AND expires_at > CURRENT_TIMESTAMP
    FOR UPDATE
""")


_EXPIRED_POSTGRES_CLAIM = text("""
    SELECT claim_token
    FROM runtime_execution_claims
    WHERE claim_key = :claim_key
      AND expires_at <= CURRENT_TIMESTAMP
""")


async def expired_workflow_run_claim_token(run_id: str) -> str | None:
    """Token of a Workflow Run lease whose owner stopped renewing it, if any.

    A delivery that would take such a lease over is the successor of a lost
    owner and must go through claim-loss recovery instead of executing.
    """
    from packages.core.database import create_worker_session

    async with create_worker_session()() as db:
        info = getattr(db, "info", None)
        if isinstance(info, dict):
            info[DATABASE_LEASE_CONTROL_INFO_KEY] = True
        token = (await db.execute(
            _EXPIRED_POSTGRES_CLAIM,
            {"claim_key": f"{ExecutionClaimKind.WORKFLOW_RUN.value}:{run_id}"},
        )).scalar_one_or_none()
        await db.commit()
        return str(token) if token else None


async def workflow_run_interrupted_without_owner(run_id: str) -> bool:
    """Whether a run's last node is still marked running with no lease at all.

    Its owner exited (a process time limit, a crash in its own failure
    handling) and the clean exit released the lease, so no expiry surfaces
    it. A delivery that finds it, such as a broker redelivery, a task retry
    or the unclaimed-dispatch sweep, must go through claim-loss recovery
    instead of executing from scratch.
    """
    from sqlalchemy import or_, select

    from packages.core.database import create_worker_session
    from packages.core.models.execution_claim import RuntimeExecutionClaim
    from packages.core.models.workflow import WorkflowRun
    from packages.core.services.workflow_claim_recovery import (
        MANUAL_STEP_EXECUTION_DRIVER,
        WORKFLOW_EXECUTION_DRIVER_TRIGGER_FIELD,
    )
    from packages.core.services.workflow_run_trace import execution_trace_capacity

    driver =WorkflowRun.trigger_data[WORKFLOW_EXECUTION_DRIVER_TRIGGER_FIELD].astext
    async with create_worker_session()() as db:
        info = getattr(db, "info", None)
        if isinstance(info, dict):
            info[DATABASE_LEASE_CONTROL_INFO_KEY] = True
        run = (await db.execute(
            select(WorkflowRun)
            .outerjoin(
                RuntimeExecutionClaim,
                RuntimeExecutionClaim.claim_key
                == f"{ExecutionClaimKind.WORKFLOW_RUN.value}:{run_id}",
            )
            .where(
                WorkflowRun.id == run_id,
                WorkflowRun.status == "running",
                RuntimeExecutionClaim.claim_key.is_(None),
                WorkflowRun.execution_trace[-1]["status"].astext == "running",
                or_(driver.is_(None), driver != MANUAL_STEP_EXECUTION_DRIVER),
            )
        )).scalar_one_or_none()
        await db.commit()
        # A full trace stops recording, so its last ``running`` entry may be
        # long settled; that is no evidence of an interrupted node.
        return run is not None and len(run.execution_trace or []) < execution_trace_capacity(run)


async def scheduled_run_has_live_execution_claim(db, run_id: str) -> bool:
    """Lock and report the authoritative execution lease for one occurrence."""

    claim_key = f"{ExecutionClaimKind.SCHEDULED_RUN.value}:{run_id}"
    current = (await db.execute(
        _LIVE_POSTGRES_CLAIM,
        {"claim_key": claim_key},
    )).scalar_one_or_none()
    return current is not None


async def revoke_workflow_run_execution_claims(
    db,
    run_ids: Iterable[str],
) -> int:
    """Revoke Workflow Run leases inside the caller's control transaction."""

    claim_keys = {
        f"{ExecutionClaimKind.WORKFLOW_RUN.value}:{str(run_id).strip()}"
        for run_id in run_ids
        if str(run_id).strip()
    }
    if not claim_keys:
        return 0
    result = await db.execute(
        delete(RuntimeExecutionClaim).where(
            RuntimeExecutionClaim.claim_key.in_(claim_keys)
        )
    )
    return int(result.rowcount or 0)


async def _run_claim_statement(statement, parameters: dict) -> bool:
    """Execute one short claim transaction on a disposable worker session."""
    from packages.core.database import create_worker_session

    async with create_worker_session()() as db:
        info = getattr(db, "info", None)
        if isinstance(info, dict):
            # The lease fences the very business work that holds this loop's
            # admission permits. Queueing its renewal behind that work turns
            # load into self-inflicted claim loss.
            info[DATABASE_LEASE_CONTROL_INFO_KEY] = True
        result = (await db.execute(statement, parameters)).scalar_one_or_none()
        await db.commit()
        return result is not None


async def _acquire_postgres_execution_claim(
    claim_key: str,
    token: str,
    *,
    lease_ttl_seconds: int,
    expired_claim_token: str | None = None,
    handoff_claim_token: str | None = None,
) -> bool:
    if handoff_claim_token is not None:
        # One-shot adoption: the token swap succeeds for exactly one
        # successor, so duplicate deliveries of one handoff cannot both run.
        adopted = await _run_claim_statement(
            _ADOPT_POSTGRES_CLAIM,
            {
                "claim_key": claim_key,
                "claim_token": token,
                "ttl_seconds": lease_ttl_seconds,
                "handoff_claim_token": handoff_claim_token,
            },
        )
        if adopted:
            return True
    if expired_claim_token is not None:
        return await _run_claim_statement(
            _TAKE_OVER_EXPIRED_POSTGRES_CLAIM,
            {
                "claim_key": claim_key,
                "claim_token": token,
                "ttl_seconds": lease_ttl_seconds,
                "expired_claim_token": expired_claim_token,
            },
        )
    return await _run_claim_statement(
        _ACQUIRE_POSTGRES_CLAIM,
        {
            "claim_key": claim_key,
            "claim_token": token,
            "ttl_seconds": lease_ttl_seconds,
        },
    )


async def _extend_postgres_execution_claim(
    claim_key: str,
    token: str,
    *,
    lease_ttl_seconds: int,
) -> bool:
    return await _run_claim_statement(
        _EXTEND_POSTGRES_CLAIM,
        {
            "claim_key": claim_key,
            "claim_token": token,
            "ttl_seconds": lease_ttl_seconds,
        },
    )


async def _release_postgres_execution_claim(
    claim_key: str,
    token: str,
) -> bool:
    return await _run_claim_statement(
        _RELEASE_POSTGRES_CLAIM,
        {"claim_key": claim_key, "claim_token": token},
    )


@asynccontextmanager
async def _postgres_execution_claim(
    resource_id: str,
    token: str,
    *,
    claim_key: str,
    lease_ttl_seconds: int,
    expired_claim_token: str | None = None,
    handoff_claim_token: str | None = None,
    handoff: asyncio.Event | None = None,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Own one durable PostgreSQL lease without holding its DB connection."""
    granted = await _acquire_postgres_execution_claim(
        claim_key,
        token,
        lease_ttl_seconds=lease_ttl_seconds,
        **({"expired_claim_token": expired_claim_token} if expired_claim_token is not None else {}),
        **({"handoff_claim_token": handoff_claim_token} if handoff_claim_token is not None else {}),
    )
    try:
        yield _claim(
            resource_id,
            token,
            granted=granted,
            reason=CLAIM_GRANTED if granted else CLAIM_HELD,
            claim_key=claim_key,
            handoff=handoff,
        )
    finally:
        if granted and handoff is not None and handoff.is_set():
            logger.info("Execution claim %s retained for handoff", claim_key)
        elif granted:
            try:
                await _release_postgres_execution_claim(claim_key, token)
            except Exception:
                # Expiry remains the crash-recovery boundary if cleanup is
                # unavailable; never hide a completed business result.
                logger.warning(
                    "Failed to release execution claim %s",
                    claim_key,
                    exc_info=True,
                )


@asynccontextmanager
async def _renewable_execution_claim(
    resource_id: str,
    *,
    kind: ExecutionClaimKind,
    expired_claim_token: str | None = None,
    handoff_claim_token: str | None = None,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    policy = ExecutionClaimPolicyFactory.create(kind)
    token = generate_ulid()
    claim_key = f"{policy.kind.value}:{resource_id}"
    handoff = asyncio.Event()
    # Measured before the statement is sent, so the local deadline can only
    # be earlier than the expiry PostgreSQL actually wrote.
    acquire_started = time.monotonic()
    async with _postgres_execution_claim(
        resource_id,
        token,
        claim_key=claim_key,
        lease_ttl_seconds=policy.lease_ttl_seconds,
        handoff=handoff,
        **({"expired_claim_token": expired_claim_token} if expired_claim_token is not None else {}),
        **({"handoff_claim_token": handoff_claim_token} if handoff_claim_token is not None else {}),
    ) as postgres_claim:
        if not postgres_claim:
            yield postgres_claim
            return

        lost = asyncio.Event()
        terminal_committed = asyncio.Event()
        owner_task = asyncio.current_task()
        trust_window = (
            policy.lease_ttl_seconds
            - execution_lease_safety_margin(policy.lease_ttl_seconds)
        )

        async def _heartbeat() -> None:
            delay_seconds = _WORKFLOW_RUN_EXECUTION_HEARTBEAT_SECONDS
            trusted_until = acquire_started + trust_window
            transient_failures = 0
            while True:
                await asyncio.sleep(delay_seconds)
                if terminal_committed.is_set():
                    return
                renewal_started = time.monotonic()
                try:
                    extended = await asyncio.wait_for(
                        _extend_postgres_execution_claim(
                            claim_key,
                            token,
                            lease_ttl_seconds=policy.lease_ttl_seconds,
                        ),
                        timeout=_WORKFLOW_RUN_EXECUTION_RENEWAL_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    extended = None
                except Exception:
                    logger.warning(
                        "%s %s lease renewal failed",
                        policy.resource_label,
                        resource_id,
                        exc_info=True,
                    )
                    extended = None
                if terminal_committed.is_set():
                    return
                if extended is True:
                    if transient_failures:
                        logger.info(
                            "%s %s lease renewal recovered after %d failed "
                            "attempt(s)",
                            policy.resource_label,
                            resource_id,
                            transient_failures,
                        )
                    transient_failures = 0
                    trusted_until = renewal_started + trust_window
                    delay_seconds = _WORKFLOW_RUN_EXECUTION_HEARTBEAT_SECONDS
                    continue
                remaining = trusted_until - time.monotonic()
                if extended is None and remaining > 0:
                    # Unreachable is not lost. Nobody else can take an
                    # unexpired row, so keep working and keep retrying with
                    # backoff until the last confirmed expiry is near.
                    transient_failures += 1
                    delay_seconds = min(
                        _WORKFLOW_RUN_EXECUTION_RENEWAL_RETRY_SECONDS
                        * (2 ** min(transient_failures - 1, 8)),
                        _WORKFLOW_RUN_EXECUTION_HEARTBEAT_SECONDS,
                        remaining,
                    )
                    logger.warning(
                        "%s %s lease renewal unavailable (attempt %d); "
                        "the lease stays valid for %.0fs more, retrying in "
                        "%.1fs",
                        policy.resource_label,
                        resource_id,
                        transient_failures,
                        remaining,
                        delay_seconds,
                    )
                    continue
                if terminal_committed.is_set():
                    return
                logger.error(
                    "%s %s lost its execution claim (%s)",
                    policy.resource_label,
                    resource_id,
                    "lease token no longer held"
                    if extended is False
                    else f"no renewal confirmed for {trust_window:.0f}s",
                )
                lost.set()
                # Cancellation is cooperative and provider wrappers sometimes
                # suppress one CancelledError. Keep the owner poisoned until
                # the claim context exits so it cannot cross a later await and
                # commit under an expired fencing token.
                while (
                    not terminal_committed.is_set()
                    and owner_task is not None
                    and not owner_task.done()
                ):
                    owner_task.cancel()
                    await asyncio.sleep(0)
                return

        heartbeat = asyncio.create_task(
            _heartbeat(),
            name=(
                f"execution-claim-heartbeat:"
                f"{policy.resource_label}:{resource_id}"
            ),
        )
        try:
            try:
                claim = _claim(
                    resource_id,
                    token,
                    granted=True,
                    reason=CLAIM_GRANTED,
                    lost=lost,
                    terminal_committed=terminal_committed,
                    lost_error_type=policy.lost_error_type,
                    resource_label=policy.resource_label,
                    claim_key=claim_key,
                    handoff=handoff,
                )
                yield claim
            except asyncio.CancelledError as exc:
                if lost.is_set():
                    raise policy.lost_error_type(
                        f"{policy.resource_label} {resource_id} lost its execution claim"
                    ) from exc
                raise
            claim.raise_if_lost()
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat


@asynccontextmanager
async def workflow_run_execution_claim(
    run_id: str,
    *,
    expired_claim_token: str | None = None,
    handoff_claim_token: str | None = None,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Yield one renewable, exclusive execution claim for ``run_id``.

    ``handoff_claim_token`` adopts a lease a recovery owner retained for this
    delivery; when that lease is gone the normal acquisition rules apply.
    """

    async with _renewable_execution_claim(
        run_id,
        kind=ExecutionClaimKind.WORKFLOW_RUN,
        **({"expired_claim_token": expired_claim_token} if expired_claim_token is not None else {}),
        **({"handoff_claim_token": handoff_claim_token} if handoff_claim_token is not None else {}),
    ) as claim:
        yield claim


@asynccontextmanager
async def agent_task_execution_claim(
    task_id: str,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Yield one renewable, exclusive execution claim for an Agent Task."""

    async with _renewable_execution_claim(
        task_id,
        kind=ExecutionClaimKind.AGENT_TASK,
    ) as claim:
        yield claim


@asynccontextmanager
async def task_plan_execution_claim(
    task_id: str,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Yield one renewable claim for billable planning of a Task."""

    async with _renewable_execution_claim(
        task_id,
        kind=ExecutionClaimKind.TASK_PLAN,
    ) as claim:
        yield claim


@asynccontextmanager
async def scheduled_run_execution_claim(
    run_id: str,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Yield one renewable claim for a scheduled occurrence's child work."""

    async with _renewable_execution_claim(
        run_id,
        kind=ExecutionClaimKind.SCHEDULED_RUN,
    ) as claim:
        yield claim


@asynccontextmanager
async def scheduled_job_skill_generation_claim(
    job_id: str,
    revision: int,
) -> AsyncIterator[WorkflowRunExecutionClaim]:
    """Yield one renewable claim for a Job's exact prompt revision."""

    resource_id = f"{job_id}:{int(revision)}"
    async with _renewable_execution_claim(
        resource_id,
        kind=ExecutionClaimKind.SCHEDULED_JOB_SKILL,
    ) as claim:
        yield claim


__all__ = [
    "AGENT_TASK_EXECUTION_LEASE_TTL_SECONDS",
    "AGENT_TASK_EXECUTION_RECHECK_SECONDS",
    "AgentTaskExecutionClaimLost",
    "CLAIM_GRANTED",
    "CLAIM_HELD",
    "DATABASE_LEASE_CONTROL_INFO_KEY",
    "ExecutionClaimPolicy",
    "ExecutionClaimPolicyFactory",
    "WORKFLOW_RUN_EXECUTION_LEASE_TTL_SECONDS",
    "SCHEDULED_RUN_EXECUTION_LEASE_TTL_SECONDS",
    "SCHEDULED_RUN_EXECUTION_RECHECK_SECONDS",
    "SCHEDULED_JOB_SKILL_GENERATION_LEASE_TTL_SECONDS",
    "TASK_PLAN_EXECUTION_LEASE_TTL_SECONDS",
    "TASK_PLAN_EXECUTION_RECHECK_SECONDS",
    "ScheduledJobSkillGenerationClaimLost",
    "ScheduledRunExecutionClaimLost",
    "TaskPlanExecutionClaimLost",
    "WorkflowRunExecutionClaim",
    "WorkflowRunExecutionClaimLost",
    "agent_task_execution_claim",
    "commit_fenced_execution_boundary",
    "execution_lease_safety_margin",
    "expired_workflow_run_claim_token",
    "scheduled_run_execution_claim",
    "scheduled_run_has_live_execution_claim",
    "scheduled_job_skill_generation_claim",
    "task_plan_execution_claim",
    "revoke_workflow_run_execution_claims",
    "workflow_run_execution_claim",
    "workflow_run_interrupted_without_owner",
]
