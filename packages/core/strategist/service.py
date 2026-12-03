"""Strategist orchestration entry point.

``run_review(workspace_id)`` does one full cycle:

  1. Load workspace + check it exists.
  2. Dedupe: if a review just ran in the last `min_gap` seconds AND
     produced open proposals, skip — the operator hasn't acted yet.
  3. Gather context (goals, tasks, memory).
  4. Single Claude call → validated Proposal.
  5. Cross-check service_keys against the workspace allowlist.
  6. Write Task rows with status='proposed', tagged with review_id.
  7. Post a single proposal card in workspace_chat with a ``pending_action``
     so the operator can [Approve all] / [Always approve] / [Reject all].
  8. Optionally write a ``learning`` memory note about the review.

``approve_proposal`` / ``reject_proposal`` mutate the cohort all-at-once
when the operator clicks the chat card.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.goals import GoalStatus
from packages.core.constants.approvals import (
    APPROVAL_LIVE_STATUSES,
    ApprovalOriginKind,
    ApprovalStatus,
)
from packages.core.constants.pending_actions import PendingActionKind
from packages.core.constants.proposal import ProposalItemKind, ProposalItemStatus
from packages.core.constants.review import (
    DEFAULT_REVIEW_LEASE_SECONDS,
    ReviewRunStatus,
    ReviewSkipReason,
)
from packages.core.constants.task import CancelSource, TaskStatus
from packages.core.constants.workflow import WORKFLOW_RUN_OPEN_STATUSES
from packages.core.models.base import generate_ulid
from packages.core.models.goal import Goal
from packages.core.models.review_run import ReviewRun
from packages.core.models.task import Conversation, Message, Task
from packages.core.models.workflow import WorkflowBinding, WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.ai.runtime import runtime_strategist_review_billing_context
from packages.core.ai.runtime.task_requirements import merge_task_runtime_capabilities
from packages.core.proposals.constants import strategist_action_label
from packages.core.services.hitl_options import DEFAULT_APPROVAL_OPTIONS
from packages.core.constants.runtime_principal import RuntimePrincipalKind
from packages.core.services.runtime_authorization import authorize_runtime_action
from packages.core.services.runtime_authorization.domain import RuntimeAuthorizationAccess
from packages.core.services.task_dependencies import dependency_ids_from_details, details_with_dependency_state
from packages.core.services.task_service import update_task
from packages.core.services.task_execution_origin import record_manual_task_execution
from packages.core.services.workspace_autonomy import workspace_allows_manual_work
from packages.core.services.workspace_work_reconciliation import (
    reconcile_active_work_batches,
    stale_reconciliation_results,
    task_ids_with_open_human_requests,
)
from packages.core.services.workspace_readiness import (
    evaluate_workspace_blocking_setup,
    normalize_workspace_setup_task_key,
)
from packages.core.strategist.context import gather_context
from packages.core.strategist.execution_presentation import execution_review_metadata
from packages.core.strategist.prompt import generate_proposal
from packages.core.strategist.proposal import (
    Proposal,
    ProposedHumanRequest,
    ProposedReport,
    ProposedTask,
)
from packages.core.strategist.triggers import ReviewTrigger, ReviewTriggerKind
from packages.core.workspace_chat import service as chat_service

logger = logging.getLogger(__name__)

_STRATEGIST_SETTINGS_KEY = "strategist"
_STRATEGIST_ACTIVITY_TERMINAL_STATES = frozenset({"completed", "skipped", "failed"})


def _restrict_proposal_to_setup_work(
    proposal: Proposal,
    setup_status,
) -> bool:
    """Fail closed to Blueprint setup work at the persistence boundary.

    Returns ``True`` when the setup gate was active. Model-authored Task keys
    are never setup authorization: automated setup enters through the exact
    Blueprint ScheduledJob admitted by the scheduler gate. Only matching human
    requests may survive here.
    """

    if setup_status is None or not setup_status.blocks_work:
        return False

    allowed_keys = {
        normalize_workspace_setup_task_key(value)
        for value in setup_status.details.get("allowed_setup_task_keys") or []
        if normalize_workspace_setup_task_key(value)
    }
    proposal.tasks = []
    proposal.human_requests = [
        request
        for request in proposal.human_requests
        if normalize_workspace_setup_task_key(request.request_key) in allowed_keys
    ]
    proposal.experiments = []
    proposal.workflow_runs = []
    proposal.automation_changes = []
    proposal.workflow_changes = []
    proposal.goal_changes = []
    proposal.retry_task_ids = []
    return True


_DEFAULT_SETUP_INPUT_QUESTION = (
    "Complete the remaining Workspace setup requirements before ordinary "
    "work can start."
)


def _blocking_setup_input_question(setup_status) -> str:
    details = setup_status.details if setup_status is not None else {}
    details = details if isinstance(details, dict) else {}
    for result in details.get("incomplete_checks") or []:
        if not isinstance(result, dict):
            continue
        question = str(result.get("question") or "").strip()
        if question:
            return question[:1000]
    reasons = [
        str(result.get("reason") or "").strip()
        for result in details.get("incomplete_checks") or []
        if isinstance(result, dict) and str(result.get("reason") or "").strip()
    ]
    if reasons:
        return (" ".join(reasons))[:1000]
    return _DEFAULT_SETUP_INPUT_QUESTION


async def _workspace_has_waiting_input(
    db: AsyncSession,
    workspace_id: str,
) -> bool:
    from packages.core.models.participant import HumanCommitment

    existing = (await db.execute(
        select(HumanCommitment.id).where(
            HumanCommitment.workspace_id == workspace_id,
            HumanCommitment.request_kind == "input",
            HumanCommitment.status == "waiting",
        ).limit(1)
    )).scalar_one_or_none()
    return existing is not None


async def _ensure_blocking_setup_human_request(
    db: AsyncSession,
    workspace: Workspace,
    proposal: Proposal,
    setup_status,
) -> None:
    """Mint one setup Need Input when the Blueprint gate is still open.

    Completeness lives in WS-03. This only injects a generic allowlisted
    human_request so the operator is asked again until those checks pass.
    Waiting input cards are reused instead of duplicated.
    """

    if setup_status is None or not setup_status.blocks_work:
        return

    allowed_keys = list(dict.fromkeys(
        normalize_workspace_setup_task_key(value)
        for value in setup_status.details.get("allowed_setup_task_keys") or []
        if normalize_workspace_setup_task_key(value)
    ))
    allowed_key_set = set(allowed_keys)
    if not allowed_keys:
        return
    if await _workspace_has_waiting_input(db, workspace.id):
        proposal.human_requests = []
        return
    if any(
        normalize_workspace_setup_task_key(request.request_key) in allowed_key_set
        for request in proposal.human_requests
    ):
        return

    request_key = allowed_keys[0]
    question = _blocking_setup_input_question(setup_status)
    if len(question) < 8:
        question = _DEFAULT_SETUP_INPUT_QUESTION
    proposal.human_requests = [
        ProposedHumanRequest(
            request_key=request_key,
            request_kind="input",
            question=question,
        )
    ]


async def _post_strategist_activity(
    workspace: Workspace,
    *,
    stage: str,
    body: str,
    review_id: str | None = None,
    message_id: str | None = None,
) -> str | None:
    """Best-effort progress receipt for one Workspace Chat review line.

    Strategist reviews can spend a meaningful amount of time assembling
    evidence and waiting for the model.  Use a short-lived independent
    session so each stage update is committed and visible immediately without
    committing the review transaction that owns the business result.
    """
    try:
        from packages.core.database import async_session

        async with async_session() as activity_db:
            activity = None
            if message_id is not None:
                activity = (await activity_db.execute(
                    select(Message)
                    .join(Conversation, Conversation.id == Message.conversation_id)
                    .where(
                        Message.id == message_id,
                        Message.message_kind == "strategist_activity",
                        Conversation.entity_id == workspace.entity_id,
                        Conversation.workspace_id == workspace.id,
                    )
                    .with_for_update(of=Message)
                )).scalar_one_or_none()
                if activity is not None:
                    current = (activity.meta or {}).get("strategist_activity")
                    if not isinstance(current, dict) or current.get("review_id") != review_id:
                        return None
                    if current.get("state") != "running":
                        return message_id
                    activity.content = body
                    activity.meta = {
                        **(activity.meta or {}),
                        "strategist_activity": {**current, "stage": stage},
                    }
            if activity is None:
                activity = await chat_service.post_message(
                    activity_db,
                    entity_id=workspace.entity_id,
                    workspace_id=workspace.id,
                    body=body,
                    message_kind="strategist_activity",
                    author_kind="agent",
                    refs=[{"type": "workspace", "id": workspace.id}],
                    meta={
                        "strategist_activity": {
                            "stage": stage,
                            "state": "running",
                            "started_at": datetime.now(timezone.utc).isoformat(),
                            **({"review_id": review_id} if review_id else {}),
                        },
                    },
                    publish_event=False,
                )
            await activity_db.commit()
            try:
                await chat_service.publish_workspace_chat_message_event(
                    workspace.entity_id,
                    workspace_id=workspace.id,
                    message=activity,
                )
            except Exception:  # noqa: BLE001 — persisted progress still owns the next stage
                logger.debug(
                    "Strategist: failed to publish activity stage=%s workspace=%s",
                    stage,
                    workspace.id,
                    exc_info=True,
                )
            return activity.id
    except Exception:  # noqa: BLE001 — status must never fail the review
        logger.debug(
            "Strategist: failed to post activity stage=%s workspace=%s",
            stage,
            workspace.id,
            exc_info=True,
        )
        return None


def _mark_strategist_activity_terminal(message: Message, *, state: str) -> bool:
    if state not in _STRATEGIST_ACTIVITY_TERMINAL_STATES:
        return False
    meta = dict(message.meta or {})
    activity = meta.get("strategist_activity")
    if not isinstance(activity, dict):
        return False
    current_state = activity.get("state")
    if current_state != "running" and not (
        state == "failed" and current_state == "skipped"
    ):
        return False
    meta["strategist_activity"] = {
        **activity,
        "state": state,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    message.meta = meta
    return True


async def _set_strategist_activity_terminal(
    *,
    entity_id: str,
    workspace_id: str,
    state: str,
    message_id: str | None = None,
    review_id: str | None = None,
) -> bool:
    """Persist and publish exact terminal activity transitions, best-effort."""
    if state not in _STRATEGIST_ACTIVITY_TERMINAL_STATES:
        return False
    if (message_id is None) == (review_id is None):
        return False
    try:
        from packages.core.database import async_session

        async with async_session() as activity_db:
            eligible_states = (
                ("running", "skipped") if state == "failed" else ("running",)
            )
            query = (
                select(Message)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.entity_id == entity_id,
                    Conversation.workspace_id == workspace_id,
                    Message.message_kind == "strategist_activity",
                    Message.meta["strategist_activity"]["state"].astext.in_(
                        eligible_states
                    ),
                )
                # Recovery and the expired worker may finish the same row from
                # independent sessions. Serialize them, then let ``failed``
                # upgrade a stale worker's provisional ``skipped`` terminal.
                .with_for_update(of=Message)
            )
            if message_id is not None:
                query = query.where(Message.id == message_id)
            else:
                query = query.where(
                    Message.meta["strategist_activity"]["review_id"].astext == review_id,
                )
            messages = list((await activity_db.execute(query)).scalars())
            transitioned = [
                message
                for message in messages
                if _mark_strategist_activity_terminal(message, state=state)
            ]
            if not transitioned:
                return False
            await activity_db.commit()
            for message in transitioned:
                await chat_service.publish_workspace_chat_message_event(
                    entity_id,
                    workspace_id=workspace_id,
                    message=message,
                )
            return True
    except Exception:  # noqa: BLE001 — status must never fail the review
        logger.debug(
            "Strategist: failed to finish activity state=%s workspace=%s message=%s review=%s",
            state,
            workspace_id,
            message_id,
            review_id,
            exc_info=True,
        )
        return False


async def _finish_strategist_activity(
    workspace: Workspace,
    *,
    message_id: str | None,
    state: str,
) -> bool:
    if message_id is None:
        return False
    return await _set_strategist_activity_terminal(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        message_id=message_id,
        state=state,
    )


async def finish_strategist_review_activity(
    *,
    entity_id: str,
    workspace_id: str,
    review_id: str,
    state: str,
) -> bool:
    """Finish only activity rows owned by one Strategist review attempt."""
    return await _set_strategist_activity_terminal(
        entity_id=entity_id,
        workspace_id=workspace_id,
        review_id=review_id,
        state=state,
    )


def review_shows_progress(trigger: ReviewTrigger) -> bool:
    """Progress lines are for a person waiting; a background review speaks only with a result."""
    return trigger.is_human_initiated


class StrategistError(Exception):
    pass


class StrategistLeaseLost(StrategistError):
    """Raised when a review can no longer fence its business transaction."""


async def _lock_proposal_workspace(db: AsyncSession, workspace: Workspace) -> Workspace:
    """Reacquire lifecycle after a proposal item commits its dispatch receipt."""
    from packages.core.services.workspace_access import lock_workspace_access_boundary

    current = await lock_workspace_access_boundary(
        db, workspace_id=workspace.id, entity_id=workspace.entity_id,
    )
    if not workspace_allows_manual_work(current):
        raise StrategistError("Workspace is unavailable for proposal execution")
    return current


async def _strategist_permission_decision(
    db: AsyncSession,
    *,
    workspace: Workspace,
    action_key: str | None,
    capability_id: str | None,
    task_id: str | None = None,
):
    """Authorize the system strategist before entering governance/HITL.

    Proposal governance is still subject to workspace policy and human
    approval. This separate infra decision only verifies that the trusted
    system-worker plane is allowed to evaluate the proposal in its workspace.
    """
    return await authorize_runtime_action(
        db,
        entity_id=workspace.entity_id,
        user_id=None,
        workspace_id=workspace.id,
        action_key=action_key,
        capability_id=capability_id,
        access=RuntimeAuthorizationAccess.ACTION,
        principal_kind=RuntimePrincipalKind.SYSTEM_WORKER,
        task_id=task_id,
    )


# ── Main entry ────────────────────────────────────────────────────────

async def run_review(
    db: AsyncSession,
    workspace_id: str,
    *,
    trigger: "ReviewTrigger | ReviewTriggerKind | str" = ReviewTriggerKind.SCHEDULED,
    briefing_markdown: Optional[str] = None,
    review_run=None,
    review_lease_owner: str | None = None,
    activity_review_id: str | None = None,
    initial_activity_message_id: str | None = None,
    automation_context: dict | None = None,
    user_id: str | None = None,
) -> dict:
    """Run one Strategist review cycle. Caller commits.

    ``trigger`` carries the typed :class:`ReviewTriggerKind` plus opaque
    detail prose. Suppression is decided from the kind and nothing else:

    * a suppressible trigger (SCHEDULED / EVENT) that is blocked returns a
      ``skipped`` result — nobody is waiting, and piling proposals on top
      of undecided ones is worse than waiting a cycle;
    * a HUMAN_REQUESTED trigger that is blocked returns a structured
      ``needs_decision`` result naming what blocks it. It is never dropped
      on the floor: somebody asked and is waiting for an answer.

    A skipped review posts nothing to Workspace chat: an undecided card
    only holds its own decision, never the conversation.

    ``review_run`` supplies the durable admission, execution lease, and
    atomic terminal receipt for either prompt path. Only
    ``briefing_markdown`` is gated by strategist_review_v2 (M5/M6): the
    deterministic ReviewBriefing replaces legacy context sections. Both
    prompt paths use the same Proposal governance and approval policy.
    """
    trigger = ReviewTrigger.coerce(trigger)
    workspace = (await db.execute(
        select(Workspace)
        .execution_options(populate_existing=True)
        .where(
            Workspace.id == workspace_id,
            Workspace.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if workspace is None:
        raise StrategistError(
            f"workspace {workspace_id} not found (or in soft-delete trash)",
        )

    # Pausing autonomy stops unsolicited reviews, not an operator's request.
    if not workspace_allows_manual_work(workspace) or (
        workspace.status == "paused" and not trigger.is_human_initiated
    ):
        logger.info("Strategist: workspace %s is %s — skipping", workspace_id, workspace.status)
        await _finish_strategist_activity(
            workspace,
            message_id=initial_activity_message_id,
            state="skipped",
        )
        return {
            "workspace_id": workspace_id,
            "skipped": True,
            "reason": ReviewSkipReason.WORKSPACE_INACTIVE,
            "workspace_status": workspace.status,
        }

    review_id = (
        review_run.id
        if review_run is not None
        else activity_review_id or generate_ulid()
    )
    activity_message_id = initial_activity_message_id
    if activity_message_id is None and review_shows_progress(trigger):
        activity_message_id = await _post_strategist_activity(
            workspace,
            stage="collecting_feedback",
            body=(
                "🧭 Manor AI is collecting workspace feedback, goals, tasks, "
                "and recent evidence…"
            ),
            review_id=review_id,
        )

    measurement_refresh = await _refresh_internal_goal_measurements_for_review(db, workspace)
    if measurement_refresh["measured"] or measurement_refresh["errors"]:
        # Strategist must reason over the latest execution evidence, including
        # cases where the review later skips because an active work batch or
        # open proposal still needs operator attention.
        await db.commit()

    work_batch_reconciliation = await reconcile_active_work_batches(db, workspace)
    stale_work_batches = stale_reconciliation_results(work_batch_reconciliation)
    if work_batch_reconciliation:
        # Persist completion/stall state before any early return below.
        await db.commit()

    # A watch finding still gets looked at while work or a decision is open, but
    # that review may only tell, ask and retry: no more work piles up behind it.
    watch_limited = False

    # Autonomous reviews wait for the whole work batch, not one completed
    # sibling. A human-requested review still reports to its operator.
    if trigger.kind.suppressible:
        active_batch = await _active_work_batch_with_open_tasks(db, workspace)
        if active_batch and trigger.kind is ReviewTriggerKind.WATCH:
            watch_limited = True
        elif active_batch:
            logger.info(
                "Strategist: active work batch %s still has %d open task(s); skipping scheduled review",
                active_batch["batch_id"],
                len(active_batch["open_task_ids"]),
            )
            await _finish_strategist_activity(
                workspace,
                message_id=activity_message_id,
                state="skipped",
            )
            return {
                "workspace_id": workspace_id,
                "skipped": True,
                "reason": ReviewSkipReason.ACTIVE_WORK_BATCH,
                **active_batch,
            }

    if review_shows_progress(trigger):
        activity_message_id = await _post_strategist_activity(
            workspace,
            stage="analyzing_context",
            body="🧭 Manor AI is analyzing workspace context and deciding what matters next…",
            review_id=review_id,
            message_id=activity_message_id,
        )
    if trigger.kind.suppressible:
        await _wait_for_chat_turns(db, workspace.id)
    ctx = await gather_context(db, workspace, trigger=trigger.label, user_id=user_id)
    ctx.work_batch_reconciliation = stale_work_batches
    starter_cleanup = await _resolve_fulfilled_starter_document_proposals(
        db,
        workspace,
        ctx,
    )
    if starter_cleanup.get("task_ids"):
        await db.commit()
        removed_ids = set(starter_cleanup["task_ids"])
        ctx.open_proposed_tasks = [
            task for task in ctx.open_proposed_tasks if task.id not in removed_ids
        ]

    # The last review still has unaccepted proposals. What happens next is
    # decided by the trigger KIND, never by the trigger text — and, for an
    # autonomous review, by how long the cohort has gone undecided: an
    # unanswered card must not stop the decision layer for good.
    revise_stale_cohort = False
    if trigger.kind is ReviewTriggerKind.WATCH:
        watch_limited = watch_limited or bool(ctx.open_proposed_tasks or ctx.open_proposed_items)
    elif (ctx.open_proposed_tasks or ctx.open_proposed_items) and trigger.kind.suppressible:
        revise_stale_cohort = await _stale_cohort_action(db, workspace, ctx)
    if (
        (ctx.open_proposed_tasks or ctx.open_proposed_items)
        and not revise_stale_cohort
        and trigger.kind is not ReviewTriggerKind.WATCH
    ):
        conflict = open_proposal_conflict(
            ctx.open_proposed_tasks,
            open_items=ctx.open_proposed_items,
        )
        await _finish_strategist_activity(
            workspace,
            message_id=activity_message_id,
            state="skipped",
        )
        if trigger.kind.suppressible:
            logger.info(
                "Strategist: %d proposals from prior review still open; skipping",
                conflict["open_count"],
            )
            return {
                "workspace_id": workspace_id,
                "skipped": True,
                "reason": ReviewSkipReason.OPEN_PROPOSALS,
                "open_count": conflict["open_count"],
            }
        # A person asked for this review and is waiting. Do not run it on
        # top of an undecided cohort, and do not swallow it either — hand
        # the conflict back so the caller can ask them what to do.
        logger.info(
            "Strategist: human-requested review blocked by %d open proposal(s); "
            "returning needs_decision",
            conflict["open_count"],
        )
        return {
            "workspace_id": workspace_id,
            "skipped": True,
            "needs_decision": True,
            "reason": ReviewSkipReason.OPEN_PROPOSALS,
            "open_count": conflict["open_count"],
            "conflict": conflict,
        }

    # Operator-declared skip conditions (recipe.strategist.cadence.
    # trigger_conditions.skip_if_any). Evaluated BEFORE the LLM call so
    # a 'skip on weekend' rule doesn't burn credits.
    matched = _evaluate_skip_conditions(ctx)
    if matched is not None:
        logger.info(
            "Strategist: trigger_condition %r matched; skipping",
            matched,
        )
        await _finish_strategist_activity(
            workspace,
            message_id=activity_message_id,
            state="skipped",
        )
        return {
            "workspace_id": workspace_id,
            "skipped": True,
            "reason": ReviewSkipReason.TRIGGER_CONDITION,
            "expression": matched,
        }

    if review_shows_progress(trigger):
        activity_message_id = await _post_strategist_activity(
            workspace,
            stage="generating_plan",
            body="🧭 Manor AI is generating the next execution plan from the reviewed evidence…",
            review_id=review_id,
            message_id=activity_message_id,
        )

    # Only pass briefing_markdown on the v2 path so the legacy call shape
    # (and anything monkeypatching generate_proposal) stays untouched.
    proposal_kwargs: dict = {}
    if user_id is not None:
        proposal_kwargs["user_id"] = user_id
    if briefing_markdown is not None:
        proposal_kwargs["briefing_markdown"] = briefing_markdown

    async with runtime_strategist_review_billing_context(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
    ):
        proposal = await generate_proposal(
            ctx,
            review_id=review_id,
            db=db,
            **proposal_kwargs,
        )

    _sanitize_governance_language(proposal, ctx)
    _suppress_starter_document_proposals(proposal, ctx)
    _suppress_meta_learning_proposals(proposal)
    _suppress_duplicate_completed_work_proposals(proposal, ctx)
    _suppress_capability_recovery_duplicates(proposal, ctx)
    _suppress_open_task_follow_ups(proposal, ctx)
    _enforce_allowlists(proposal, ctx.allowed_service_keys)
    _enforce_proposal_shape(proposal, ctx)
    await _suppress_active_workflow_run_proposals(db, workspace, proposal)
    await _suppress_tasks_on_active_run_projects(db, workspace, proposal)

    # A heartbeat is a liveness hint; this row lock is the fencing boundary.
    # Keep it through Proposal/Task/governance persistence so an expired owner
    # can never commit side effects after another worker has taken over.
    if review_run is not None:
        locked_review = (
            await db.execute(
                select(ReviewRun)
                .execution_options(populate_existing=True)
                .where(ReviewRun.id == review_run.id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        lease_deadline = locked_review.lease_expires_at if locked_review else None
        if lease_deadline is not None and lease_deadline.tzinfo is None:
            lease_deadline = lease_deadline.replace(tzinfo=timezone.utc)
        lease_now = datetime.now(timezone.utc)
        if (
            locked_review is None
            or locked_review.status != ReviewRunStatus.RUNNING
            or locked_review.lease_owner != review_lease_owner
            or lease_deadline is None
            or lease_deadline <= lease_now
        ):
            logger.warning(
                "Strategist: review %s lost its execution lease before persistence",
                review_run.id,
            )
            await _finish_strategist_activity(
                workspace,
                message_id=activity_message_id,
                state="failed",
            )
            raise StrategistLeaseLost(
                f"review {review_run.id} lost its execution lease"
            )
        locked_review.lease_expires_at = lease_now + timedelta(
            seconds=DEFAULT_REVIEW_LEASE_SECONDS
        )
        review_run = locked_review

    # The model call can outlive a concurrent pause/delete request. Serialize
    # the final lifecycle check with that transition before creating Tasks,
    # proposal items, approvals, Workflow runs, or Workspace changes. Whichever
    # transaction obtains the Workspace row first defines the ordering.
    locked_workspace = (
        await db.execute(
            select(Workspace)
            .execution_options(populate_existing=True)
            .where(
                Workspace.id == workspace_id,
                Workspace.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not workspace_allows_manual_work(locked_workspace) or (
        locked_workspace.status == "paused" and not trigger.is_human_initiated
    ):
        workspace_status = (
            locked_workspace.status if locked_workspace is not None else "deleted"
        )
        logger.info(
            "Strategist: workspace %s became %s before proposal persistence — skipping",
            workspace_id,
            workspace_status,
        )
        await _finish_strategist_activity(
            workspace,
            message_id=activity_message_id,
            state="skipped",
        )
        return {
            "workspace_id": workspace_id,
            "skipped": True,
            "reason": ReviewSkipReason.WORKSPACE_INACTIVE,
            "workspace_status": workspace_status,
        }
    workspace = locked_workspace

    # A cohort can start while the model is generating. The Workspace fence
    # makes this the final autonomous admission check before persistence.
    if trigger.kind.suppressible:
        active_batch = await _active_work_batch_with_open_tasks(db, workspace)
        if active_batch and trigger.kind is ReviewTriggerKind.WATCH:
            watch_limited = True
        elif active_batch:
            await _finish_strategist_activity(
                workspace,
                message_id=activity_message_id,
                state="skipped",
            )
            return {
                "workspace_id": workspace_id,
                "skipped": True,
                "reason": ReviewSkipReason.ACTIVE_WORK_BATCH,
                **active_batch,
            }
    if watch_limited:
        _limit_to_telling(proposal)

    # Revise mode: a fresh cohort replaces the undecided one; nothing new
    # leaves the open cohort (and its card) as it was.
    if revise_stale_cohort:
        if not _proposal_has_items(proposal):
            await _finish_strategist_activity(
                workspace,
                message_id=activity_message_id,
                state="skipped",
            )
            return {
                "workspace_id": workspace_id,
                "skipped": True,
                "reason": ReviewSkipReason.OPEN_PROPOSALS,
                "stale_cohort_kept": True,
            }
        await close_open_proposals(
            db,
            entity_id=workspace.entity_id,
            open_tasks=ctx.open_proposed_tasks,
            open_items=ctx.open_proposed_items,
            reason=STALE_REVISE_REASON,
            reason_code=SUPERSEDE_REASON_CODE,
            actor_kind="system",
        )

    automation_origin: dict[str, str] | None = None
    if isinstance(automation_context, dict):
        from packages.core.governance.service import (
            scheduled_automation_origin_is_valid,
        )

        scheduled_job_id = str(
            automation_context.get("scheduled_job_id") or ""
        ).strip()
        scheduled_run_id = str(
            automation_context.get("scheduled_run_id") or ""
        ).strip()
        if await scheduled_automation_origin_is_valid(
            db,
            entity_id=workspace.entity_id,
            workspace_id=workspace.id,
            scheduled_job_id=scheduled_job_id,
            scheduled_run_id=scheduled_run_id,
            execution_type="strategist_review",
        ):
            automation_origin = {
                "scheduled_job_id": scheduled_job_id,
                "scheduled_run_id": scheduled_run_id,
            }

    # Model instructions are guidance, not an authorization boundary. Re-read
    # the live Blueprint setup state while holding the Workspace fence, then
    # deterministically discard every model-authored Task and retain only
    # explicitly allowlisted human setup requests. Automated setup is owned by
    # the scheduler's exact Blueprint job gate, so a model label cannot mint
    # normal work while setup is incomplete.
    blocking_setup_status = await evaluate_workspace_blocking_setup(db, workspace)
    _restrict_proposal_to_setup_work(proposal, blocking_setup_status)
    await _ensure_blocking_setup_human_request(
        db,
        workspace,
        proposal,
        blocking_setup_status,
    )
    automatic_retries = await _retry_blocked_original_tasks(
        db, workspace, proposal.retry_task_ids,
    )

    # Frozen execution facts come from the validated, Workspace-scoped
    # observation, not from the model's prose. They are review-record
    # evidence; the owner's card shows only the summary and its decisions.
    execution_snapshot = getattr(ctx, "execution_snapshot", {}) or {}
    execution_review = execution_review_metadata(proposal, execution_snapshot)
    if review_run is not None and execution_review is not None:
        review_run.briefing = {
            **(review_run.briefing or {}),
            "execution_evidence": execution_review,
        }

    # Write Task rows + collect their ids.
    new_task_ids = await _persist_tasks(
        db,
        workspace,
        proposal,
        automation_origin=automation_origin,
    )
    # Ledger (M1): one proposal_created fact per review.
    from packages.core.ledger.adapters import record_proposal_created
    await record_proposal_created(db, workspace, review_id=review_id, task_ids=new_task_ids)
    await _record_strategist_review_evidence(
        db,
        workspace=workspace,
        proposal=proposal,
        trigger=trigger,
        task_ids=new_task_ids,
        ctx=ctx,
    )

    # Prompt generation never selects the authorization policy. Both prompt
    # paths persist the same auditable Proposal/items and resolve one cohort
    # approval before any Task can start.
    governance: dict = {}
    if (
        new_task_ids
        or proposal.human_requests
        or proposal.experiments
        or proposal.workflow_runs
        or proposal.automation_changes
        or proposal.workflow_changes
        or proposal.goal_changes
    ):
        governance = await _wire_proposal_governance(
            db,
            workspace=workspace,
            review_id=review_id,
            proposal=proposal,
            new_task_ids=new_task_ids,
        )
        workspace = await _lock_proposal_workspace(db, workspace)

    policy_denied = governance.get("outcome") == "deny"
    standing_allow = governance.get("outcome") == "allow"
    approved_task_ids: list[str] = []
    if policy_denied:
        # Governance hard block: cancel the cohort (items already marked
        # rejected/POLICY_BLOCKED by the mirror inside reject_proposal).
        await reject_proposal(
            db,
            entity_id=workspace.entity_id,
            review_id=review_id,
            only_task_ids=new_task_ids,
            only_item_ids=[],
            reason=governance.get("reason") or "Blocked by governance policy.",
            reason_code="POLICY_BLOCKED",
            actor_kind="system",
        )
    elif standing_allow and new_task_ids and workspace.status == "active":
        approved_task_ids = await approve_proposal(
            db,
            entity_id=workspace.entity_id,
            review_id=review_id,
            only_task_ids=new_task_ids,
            only_item_ids=[],
            actor_kind="system",
        )

    # Non-task items (change kinds / experiments) that resolved to
    # needs_human ride the SAME cohort card as the tasks — a proposal made
    # only of them still has to reach an operator.
    pending_items: list[dict] = []
    if governance.get("proposal_id"):
        pending_items = await _pending_item_digests(db, review_id=review_id)

    # Nothing to decide means nothing to say, unless a person asked for this
    # review and is waiting for its answer.
    should_post_proposal_card = bool(
        new_task_ids or pending_items or trigger.is_human_initiated
    )
    if (
        should_post_proposal_card
        and not pending_items
        and not trigger.is_human_initiated
        and set(new_task_ids) <= set(approved_task_ids)
    ):
        # Work already started on a standing approval asks nothing of anyone:
        # it is news, and people who asked for quiet do not get news unasked.
        from packages.core.services.workspace_autonomy import workspace_speaks_unprompted

        should_post_proposal_card = workspace_speaks_unprompted(workspace, urgency="fyi")
    auto_approved_action_key = (
        governance.get("task_action_key")
        if standing_allow else None
    )
    proposal_message: Message | None = None
    if should_post_proposal_card:
        if review_shows_progress(trigger):
            activity_message_id = await _post_strategist_activity(
                workspace,
                stage="finalizing_plan",
                body="🧭 Manor AI is preparing the plan for your Workspace Chat…",
                review_id=review_id,
                message_id=activity_message_id,
            )
        if review_run is not None:
            # The durable approval surface is part of the v2 business receipt.
            # Realtime delivery and notifications remain post-commit best effort.
            proposal_message = await _post_proposal_chat(
                workspace,
                proposal,
                new_task_ids,
                db=db,
                auto_approved=bool(approved_task_ids),
                policy_denied=policy_denied,
                pending_items=pending_items,
                auto_approved_action_key=auto_approved_action_key,
                **({"execution_review": execution_review} if execution_review is not None else {}),
            )

    report = await _checked_report(db, workspace, proposal, ctx)
    if report is not None:
        await _post_review_report(db, workspace, report, review_id=review_id)

    # ReviewRun success is the durable receipt for this exact cohort. Commit
    # it with the Tasks/Proposal/governance effects and the approval card so
    # lease recovery can never replay or hide a durable cohort.
    if review_run is not None:
        from packages.core.review import complete_review

        await complete_review(db, review_run)

    await db.commit()
    await _dispatch_automatic_task_retries(db, automatic_retries)
    if report is not None and report.importance == "act_today":
        await _notify_review_report(workspace, report, review_id=review_id)

    if proposal_message is not None:
        await _publish_proposal_chat_message(workspace, proposal_message)
        await _notify_proposal_users(
            workspace,
            proposal,
            new_task_ids,
            items=pending_items,
            auto_approved=bool(approved_task_ids),
            auto_approved_action_key=auto_approved_action_key,
        )
    elif should_post_proposal_card:
        # Legacy reviews have no durable ReviewRun receipt. Preserve their
        # existing best-effort independent-session behavior.
        await _post_proposal_chat(
            workspace,
            proposal,
            new_task_ids,
            auto_approved=bool(approved_task_ids),
            policy_denied=policy_denied,
            pending_items=pending_items,
            # Name the exact cohort action that authorised auto-execution.
            # External tasks use their dedicated high-risk standing grant.
            auto_approved_action_key=auto_approved_action_key,
            **({"execution_review": execution_review} if execution_review is not None else {}),
        )

    await _finish_strategist_activity(
        workspace,
        message_id=activity_message_id,
        state="completed",
    )

    # Surface human requests in workspace chat (M10). Best-effort —
    # the commitments are already committed above.
    if governance.get("human_requests"):
        await _post_human_request_chat(workspace, governance["human_requests"])

    result = {
        "workspace_id": workspace_id,
        "review_id": review_id,
        "task_count": len(new_task_ids),
        "task_ids": new_task_ids,
        "auto_approved": bool(approved_task_ids),
        "approved_task_ids": approved_task_ids,
        "summary": proposal.summary,
        "notes": proposal.notes,
    }
    if automatic_retries:
        result["retried_task_ids"] = [retry.task.id for retry in automatic_retries]
    if execution_review is not None:
        result["execution_review"] = execution_review
    if governance:
        result["proposal_id"] = governance.get("proposal_id")
        result["approval_outcome"] = governance.get("outcome")
        result["approval_request_id"] = governance.get("approval_request_id")
        if governance.get("validation_notes"):
            result["validation_notes"] = governance["validation_notes"]
        if governance.get("human_requests"):
            result["human_requests"] = governance["human_requests"]
        if governance.get("experiments"):
            result["experiments"] = governance["experiments"]
        if governance.get("workflow_runs"):
            result["workflow_runs"] = governance["workflow_runs"]
        if governance.get("changes"):
            result["changes"] = governance["changes"]
        if pending_items:
            result["pending_items"] = pending_items
    return result


async def _wire_proposal_governance(
    db: AsyncSession,
    *,
    workspace: Workspace,
    review_id: str,
    proposal: Proposal,
    new_task_ids: list[str],
) -> dict:
    """M7/M8 v1: persist the proposal-item cohort and resolve its approval.

    Shared by both Strategist prompt paths. Creates one ProposalRecord + one
    kind="task" item per persisted Task, runs the v1 validator (strips
    invalid basis report_refs), then asks the unified approval core ONCE
    for the whole cohort (subject = workspace.proposal.task, resource =
    the ProposalRecord). Returns what run_review needs to branch on:
    ``{proposal_id, outcome, reason, approval_request_id, validation_notes}``.
    """
    from packages.core.governance.approvals import (
        ApprovalOrigin,
        ApprovalSubject,
        resolve_approval,
    )
    from packages.core.models.consolidation_report import ConsolidationReport
    from packages.core.proposals import (
        EXTERNAL_TASK_ACTION_KEY,
        TASK_ACTION_KEY,
        create_proposal_with_items,
        get_items_for_review,
        validate_items,
    )

    rows = (await db.execute(
        select(Task).where(Task.id.in_(new_task_ids))
    )).scalars().all()
    by_id = {t.id: t for t in rows}
    # _persist_tasks appends exactly one id per ProposedTask, in order.
    pairs = [
        (pt, by_id[tid])
        for pt, tid in zip(proposal.tasks, new_task_ids)
        if tid in by_id
    ]
    record = await create_proposal_with_items(
        db,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        review_id=review_id,
        summary=proposal.summary,
        notes=proposal.notes,
        persisted_tasks=pairs,
    )
    items = await get_items_for_review(db, review_id)
    report_rows = (await db.execute(
        select(ConsolidationReport).where(ConsolidationReport.review_id == review_id)
    )).scalars().all()
    validated = await validate_items(db, record, report_rows, items)
    validation_notes = [note for _, note in validated if note]

    external_pairs = [
        (pt, task) for pt, task in pairs if pt.external_action is not None
    ]
    cohort_action_key = EXTERNAL_TASK_ACTION_KEY if external_pairs else TASK_ACTION_KEY
    cohort_risk_level = "high" if external_pairs else "low"

    # The cohort HitlRequest only concerns kind="task" items; a
    # human_requests-only proposal never mints one (M8 catalog).
    decision = None
    if pairs:
        decision = await resolve_approval(
            db,
            subject=ApprovalSubject(
                entity_id=workspace.entity_id,
                action_key=cohort_action_key,
                capability_id=None,
                resource_kind="proposal",
                resource_id=record.id,
                risk_level=cohort_risk_level,
                kind="action",
                # Proposals intrinsically need a human unless a standing grant
                # (an applicable approval policy rule) says otherwise — without this
                # flag a policy with no opinion
                # would silently auto-approve every cohort.
                requires_approval=False,
                workspace_id=workspace.id,
            ),
            origin=ApprovalOrigin(
                kind=ApprovalOriginKind.OPERATION.value,
                context={
                    "plane": "strategist_proposal",
                    "review_id": review_id,
                    "proposal_id": record.id,
                    "task_ids": list(new_task_ids),
                    "task_titles": [pt.title for pt, _ in pairs],
                    "external_task_ids": [task.id for _, task in external_pairs],
                },
            ),
            permission_decision=await _strategist_permission_decision(
                db,
                workspace=workspace,
                action_key=cohort_action_key,
                capability_id=None,
            ),
            intrinsic_rule="proposal.review",
            intrinsic_reason="Strategist proposals require operator approval before execution.",
            require_explicit_approval=workspace.status == "paused",
        )

    approval_request_id = (
        decision.request.id
        if decision is not None and decision.request is not None
        else None
    )
    if decision is not None and decision.outcome == "needs_human" and approval_request_id:
        # Stamp the open request on every item so surfaces can join back.
        for item in items:
            item.approval_request_id = approval_request_id
        await db.flush()

    human_requests = await _execute_human_request_items(
        db,
        workspace=workspace,
        record=record,
        review_id=review_id,
        proposal=proposal,
    )

    experiments = await _execute_experiment_items(
        db,
        workspace=workspace,
        record=record,
        review_id=review_id,
        proposal=proposal,
    )

    workflow_runs = await _execute_workflow_run_items(
        db,
        workspace=workspace,
        record=record,
        review_id=review_id,
        proposal=proposal,
    )

    changes = await _execute_change_items(
        db,
        workspace=workspace,
        record=record,
        review_run=record,
        review_id=review_id,
        proposal=proposal,
        report_rows=report_rows,
    )
    if changes:
        validation_notes.extend(
            digest["note"] for digest in changes if digest.get("note")
        )

    return {
        "proposal_id": record.id,
        "outcome": decision.outcome if decision is not None else None,
        "reason": decision.reason if decision is not None else None,
        "approval_request_id": approval_request_id,
        "has_external_tasks": bool(external_pairs),
        "task_action_key": cohort_action_key,
        "validation_notes": validation_notes,
        "human_requests": human_requests,
        "experiments": experiments,
        "workflow_runs": workflow_runs,
        "changes": changes,
    }


async def _execute_human_request_items(
    db: AsyncSession,
    *,
    workspace: Workspace,
    record,
    review_id: str,
    proposal: Proposal,
) -> list[dict]:
    """M10 human_request execution: persist auto-approved items, open one
    HumanCommitment per request (participant resolution deferred — queue
    by role), stamp the commitment as the item's execution root, and emit
    the ledger facts. Returns chat-surface digests."""
    proposed = list(proposal.human_requests or [])
    if not proposed:
        return []

    from datetime import timedelta

    from packages.core.humans import open_commitment
    from packages.core.ledger.adapters import record_human_request_item_auto_approved
    from packages.core.proposals import create_human_request_items

    items = await create_human_request_items(
        db, record=record, proposed_requests=proposed,
    )

    now = datetime.now(timezone.utc)
    digests: list[dict] = []
    for proposed_request, item in zip(proposed, items):
        expected_by = (
            now + timedelta(hours=proposed_request.expected_by_hours)
            if proposed_request.expected_by_hours
            else None
        )
        commitment = await open_commitment(
            db,
            entity_id=workspace.entity_id,
            workspace_id=workspace.id,
            request_kind=proposed_request.request_kind,
            source_kind="proposal_item",
            source_id=item.id,
            expected_input=proposed_request.question,
            participant_id=None,  # v1: queue by role, never by named person
            role_required=proposed_request.role_required,
            expected_by=expected_by,
            causation_id=item.id,
        )
        item.execution_root_id = commitment.id
        item.status = ProposalItemStatus.EXECUTING

        await record_human_request_item_auto_approved(
            db, item, review_id=review_id, commitment_id=commitment.id,
        )
        digests.append({
            "item_id": item.id,
            "commitment_id": commitment.id,
            "request_kind": proposed_request.request_kind,
            "question": proposed_request.question,
            "role_required": proposed_request.role_required,
            "expected_by": expected_by.isoformat() if expected_by else None,
            "options": list(proposed_request.options),
            "recommended": proposed_request.recommended,
            "recommendation_reason": proposed_request.recommendation_reason,
        })
    await db.flush()
    return digests


async def _execute_workflow_run_items(
    db: AsyncSession,
    *,
    workspace: Workspace,
    record,
    review_id: str,
    proposal: Proposal,
) -> list[dict]:
    proposed = list(getattr(proposal, "workflow_runs", None) or [])
    if not proposed:
        return []

    from packages.core.governance.approvals import (
        ApprovalOrigin,
        ApprovalSubject,
        consume_approval,
        resolve_approval,
    )
    from packages.core.proposals import create_workflow_run_items
    from packages.core.services.proposal_workflow_runs import (
        ProposalWorkflowRunError,
        ProposalWorkflowRunConflict,
        dispatch_workflow_run_item,
        mark_workflow_run_item_conflict,
        resolve_proposal_workflow_binding,
    )

    items = await create_workflow_run_items(
        db,
        record=record,
        proposed_runs=proposed,
    )
    now = datetime.now(timezone.utc)
    digests: list[dict] = []
    for proposed_run, item in zip(proposed, items):
        workspace = await _lock_proposal_workspace(db, workspace)
        digest = {
            "item_id": item.id,
            "kind": "workflow_run",
            "run_key": proposed_run.run_key,
            "workflow_ref": proposed_run.workflow_ref.model_dump(mode="json"),
            "risk_level": item.risk_level,
            "action_key": item.action_key,
            "outcome": None,
            "approval_request_id": None,
            "workflow_run_id": None,
        }
        try:
            await resolve_proposal_workflow_binding(db, item=item)
        except ProposalWorkflowRunError as exc:
            item.status = ProposalItemStatus.REJECTED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "rejected",
                "reason_code": "INSUFFICIENT_DATA",
                "comment": str(exc),
                "decided_at": now.isoformat(),
            }
            digest.update({"outcome": "rejected", "error": str(exc)})
            digests.append(digest)
            continue
        decision = await resolve_approval(
            db,
            subject=ApprovalSubject(
                entity_id=workspace.entity_id,
                action_key=item.action_key,
                capability_id="workflow.run",
                resource_kind="proposal_item",
                resource_id=item.id,
                risk_level=item.risk_level,
                kind="action",
                requires_approval=False,
                workspace_id=workspace.id,
            ),
            origin=ApprovalOrigin(
                kind=ApprovalOriginKind.OPERATION.value,
                context={
                    "plane": "strategist_proposal",
                    "review_id": review_id,
                    "proposal_id": record.id,
                    "proposal_item_id": item.id,
                    "run_key": proposed_run.run_key,
                    "workflow_ref": proposed_run.workflow_ref.model_dump(mode="json"),
                },
            ),
            permission_decision=await _strategist_permission_decision(
                db,
                workspace=workspace,
                action_key=item.action_key,
                capability_id="workflow.run",
            ),
            intrinsic_rule="proposal.workflow_run",
            intrinsic_reason=(
                "Workspace Flow runs require approval before a new execution lineage is created."
            ),
            require_explicit_approval=workspace.status == "paused",
        )
        digest["outcome"] = decision.outcome
        if decision.request is not None:
            item.approval_request_id = decision.request.id
            digest["approval_request_id"] = decision.request.id
        if decision.outcome == "allow":
            item.status = ProposalItemStatus.APPROVED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "approved",
                "reason_code": None,
                "comment": decision.reason or "standing grant",
                "decided_at": now.isoformat(),
            }
            try:
                run = await dispatch_workflow_run_item(db, item_id=item.id)
                digest["workflow_run_id"] = run.id
            except ProposalWorkflowRunConflict as exc:
                mark_workflow_run_item_conflict(item, exc)
                digest.update({"outcome": "cancelled", "error": str(exc)})
            except ProposalWorkflowRunError as exc:
                item.status = ProposalItemStatus.FAILED
                item.finished_at = datetime.now(timezone.utc)
                digest["error"] = str(exc)
            if decision.request is not None:
                await consume_approval(db, decision.request)
        elif decision.outcome == "deny":
            item.status = ProposalItemStatus.REJECTED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "rejected",
                "reason_code": "POLICY_BLOCKED",
                "comment": decision.reason,
                "decided_at": now.isoformat(),
            }
        digests.append(digest)
    await db.flush()
    return digests


async def _execute_experiment_items(
    db: AsyncSession,
    *,
    workspace: Workspace,
    record,
    review_id: str,
    proposal: Proposal,
) -> list[dict]:
    """M13 experiment items: persist + per-item governance.

    Unlike the task cohort (ONE HitlRequest for the whole cohort) each
    experiment mints its own request (subject action_key
    ``workspace.proposal.experiment``, resource = the proposal item), so a
    standing grant / policy decision applies per experiment:

      * allow (standing grant)   → Experiment row created + started, item
        ``executing`` with ``execution_root_id`` = experiment id;
      * needs_human              → item stays ``proposed`` carrying the
        pending ``approval_request_id`` (resolved by the cohort card via
        ``_mirror_item_decisions``);
      * deny                     → item ``rejected`` / POLICY_BLOCKED.

    Returns chat/result digests.
    """
    proposed = list(getattr(proposal, "experiments", None) or [])
    if not proposed:
        return []

    from packages.core.governance.approvals import (
        ApprovalOrigin,
        ApprovalSubject,
        resolve_approval,
    )
    from packages.core.proposals import EXPERIMENT_ACTION_KEY, create_experiment_items

    items = await create_experiment_items(
        db, record=record, proposed_experiments=proposed,
    )

    now = datetime.now(timezone.utc)
    digests: list[dict] = []
    for proposed_experiment, item in zip(proposed, items):
        workspace = await _lock_proposal_workspace(db, workspace)
        decision = await resolve_approval(
            db,
            subject=ApprovalSubject(
                entity_id=workspace.entity_id,
                action_key=EXPERIMENT_ACTION_KEY,
                capability_id=None,
                resource_kind="proposal_item",
                resource_id=item.id,
                risk_level=item.risk_level,
                kind="action",
                # Experiments intrinsically need a human unless a standing
                # grant (an applicable approval policy rule) says otherwise.
                requires_approval=False,
                workspace_id=workspace.id,
            ),
            origin=ApprovalOrigin(
                kind=ApprovalOriginKind.OPERATION.value,
                context={
                    "plane": "strategist_proposal",
                    "review_id": review_id,
                    "proposal_id": record.id,
                    "proposal_item_id": item.id,
                    "experiment_key": proposed_experiment.experiment_key,
                    "hypothesis": proposed_experiment.hypothesis,
                    "target_kind": proposed_experiment.target_kind,
                    "target_id": proposed_experiment.target_id,
                    "max_runs": proposed_experiment.max_runs,
                    "duration_days": proposed_experiment.duration_days,
                    "max_cost": proposed_experiment.guardrails.max_cost,
                },
            ),
            permission_decision=await _strategist_permission_decision(
                db,
                workspace=workspace,
                action_key=EXPERIMENT_ACTION_KEY,
                capability_id=None,
            ),
            intrinsic_rule="proposal.experiment",
            intrinsic_reason=(
                "Experiments require operator approval before a config "
                "overlay is applied."
            ),
            require_explicit_approval=workspace.status == "paused",
        )

        experiment_id = None
        if decision.outcome == "allow":
            item.status = ProposalItemStatus.APPROVED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "approved",
                "reason_code": None,
                "comment": decision.reason or "standing grant",
                "decided_at": now.isoformat(),
            }
            experiment = await _create_and_start_experiment_for_item(db, item)
            experiment_id = experiment.id if experiment is not None else None
        elif decision.outcome == "deny":
            item.status = ProposalItemStatus.REJECTED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "rejected",
                "reason_code": "POLICY_BLOCKED",
                "comment": decision.reason,
                "decided_at": now.isoformat(),
            }
        else:  # needs_human — the item waits on its own approval card
            if decision.request is not None:
                item.approval_request_id = decision.request.id

        digests.append({
            "item_id": item.id,
            "experiment_key": proposed_experiment.experiment_key,
            "outcome": decision.outcome,
            "experiment_id": experiment_id,
            "approval_request_id": (
                decision.request.id if decision.request is not None else None
            ),
            "risk_level": item.risk_level,
        })
    await db.flush()
    return digests


async def _execute_change_items(
    db: AsyncSession,
    *,
    workspace: Workspace,
    record,
    review_run,
    review_id: str,
    proposal: Proposal,
    report_rows,
) -> list[dict]:
    """M7/M8/M10 configuration-change items: persist → validate → govern.

    Each change item is governed INDIVIDUALLY (like experiments, unlike the
    task cohort): its action_key comes from the M8 catalog per
    kind+operation, so a standing grant on
    ``workspace.proposal.automation_change.update`` can auto-apply schedule
    tweaks while a delete still stops for a human.

      * validator reject → item already ``rejected`` (STALE_REVISION /
        DUPLICATE / INSUFFICIENT_DATA); never reaches approval;
      * allow (standing/policy) → ``apply_change_item`` runs immediately and
        the request (if any) is consumed;
      * needs_human          → item stays ``proposed`` with the pending
        ``approval_request_id`` (the cohort card applies it on approve, via
        ``_mirror_change_items_on_cohort_decision``);
      * deny (policy)        → item ``rejected`` / POLICY_BLOCKED.
    """
    proposed: list[tuple] = [
        *[("automation_change", c) for c in (proposal.automation_changes or [])],
        *[("workflow_change", c) for c in (proposal.workflow_changes or [])],
        *[("goal_change", c) for c in (proposal.goal_changes or [])],
    ]
    if not proposed:
        return []

    from packages.core.governance.approvals import (
        ApprovalOrigin,
        ApprovalSubject,
        consume_approval,
        resolve_approval,
    )
    from packages.core.proposals import (
        apply_change_item,
        create_change_items,
        validate_items,
    )

    items = await create_change_items(
        db, record=record, proposed_changes=proposed,
    )
    validated = await validate_items(db, review_run, report_rows, items)
    notes_by_item = {item.id: note for item, note in validated}

    now = datetime.now(timezone.utc)
    digests: list[dict] = []
    for (kind, proposed_change), item in zip(proposed, items):
        workspace = await _lock_proposal_workspace(db, workspace)
        digest: dict = {
            "item_id": item.id,
            "kind": kind,
            "change_key": proposed_change.change_key,
            "operation": proposed_change.operation,
            "target_kind": proposed_change.target_kind,
            "target_id": proposed_change.target_id,
            "risk_level": item.risk_level,
            "action_key": item.action_key,
            "note": notes_by_item.get(item.id),
            "outcome": None,
            "applied": False,
            "approval_request_id": None,
        }
        if item.status != ProposalItemStatus.PROPOSED:
            # Validator already rejected it (and recorded the reason).
            digest["outcome"] = "rejected"
            digest["reason_code"] = (item.decision or {}).get("reason_code")
            digests.append(digest)
            continue

        decision = await resolve_approval(
            db,
            subject=ApprovalSubject(
                entity_id=workspace.entity_id,
                action_key=item.action_key,
                capability_id=None,
                resource_kind="proposal_item",
                resource_id=item.id,
                risk_level=item.risk_level,
                kind="action",
                # Config changes intrinsically need a human unless a standing
                # grant (an applicable approval policy rule) says otherwise.
                requires_approval=False,
                workspace_id=workspace.id,
            ),
            origin=ApprovalOrigin(
                kind=ApprovalOriginKind.OPERATION.value,
                context={
                    "plane": "strategist_proposal",
                    "review_id": review_id,
                    "proposal_id": record.id,
                    "proposal_item_id": item.id,
                    "change_kind": kind,
                    "operation": proposed_change.operation,
                    "target_kind": proposed_change.target_kind,
                    "target_id": proposed_change.target_id,
                    "expected_revision": proposed_change.expected_revision,
                    "rationale": proposed_change.rationale,
                },
            ),
            permission_decision=await _strategist_permission_decision(
                db,
                workspace=workspace,
                action_key=item.action_key,
                capability_id=None,
            ),
            intrinsic_rule=f"proposal.{kind}",
            intrinsic_reason=(
                "Configuration changes require operator approval before the "
                "canonical row is edited."
            ),
            require_explicit_approval=workspace.status == "paused",
        )
        digest["outcome"] = decision.outcome
        if decision.request is not None:
            digest["approval_request_id"] = decision.request.id

        if decision.outcome == "allow":
            item.status = ProposalItemStatus.APPROVED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "approved",
                "reason_code": None,
                "comment": decision.reason or "standing grant",
                "decided_at": now.isoformat(),
            }
            result = await apply_change_item(db, item)
            digest["applied"] = result["ok"]
            digest["revision"] = result.get("revision")
            digest["error"] = result.get("error")
            digest["error_code"] = result.get("error_code")
            if result["ok"] and item.kind == "automation_change":
                await _tell_automation_changed(db, workspace, item, target_id=result.get("target_id"))
            if decision.request is not None:
                await consume_approval(db, decision.request)
        elif decision.outcome == "deny":
            item.status = ProposalItemStatus.REJECTED
            item.decided_at = now
            item.decision = {
                "decided_by": None,
                "decision": "rejected",
                "reason_code": "POLICY_BLOCKED",
                "comment": decision.reason,
                "decided_at": now.isoformat(),
            }
            digest["reason_code"] = "POLICY_BLOCKED"
        else:  # needs_human — waits on its own approval card
            if decision.request is not None:
                item.approval_request_id = decision.request.id
        digests.append(digest)
    await db.flush()
    return digests


#: Patch fields that change when an automation runs.
_RHYTHM_FIELDS = frozenset({"cron_expr", "every_seconds", "schedule_kind", "run_at", "timezone"})


async def _tell_automation_changed(
    db: AsyncSession, workspace: Workspace, item, *, target_id: str | None = None,
) -> None:
    """What Manor added, paused or re-timed by itself is always said, so it can be undone."""
    from packages.core.ai.response_language import resolve_response_locale
    from packages.core.i18n import t
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.services.workspace_tracking import rhythm_text

    payload = item.payload if isinstance(item.payload, dict) else {}
    if payload.get("target_kind") != "scheduled_job":
        return
    operation = str(payload.get("operation") or "")
    patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
    key = {
        "create": "workspace.automation_created",
        "pause": "workspace.automation_paused_by_manor",
        "resume": "workspace.automation_resumed_by_manor",
    }.get(operation)
    if key is None and operation == "update" and _RHYTHM_FIELDS & set(patch):
        key = "workspace.automation_changed"
    # A change to what an automation does, not when, is not news.
    if key is None:
        return
    job_id = str(payload.get("target_id") or target_id or "")
    job = await db.get(ScheduledJob, job_id) if job_id else None
    if job is None:
        return
    locale = await resolve_response_locale((workspace.settings or {}).get("created_by_user_id"), db=db)
    message = await chat_service.post_message(
        db,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        body=t(key, locale=locale, name=job.name or "", schedule=rhythm_text(job, locale=locale)),
        message_kind="agent_update",
        author_kind="agent",
        meta={"automation_change_item_id": item.id},
        publish_event=False,
    )
    chat_service.queue_workspace_chat_message_event_after_commit(
        db, entity_id=workspace.entity_id, workspace_id=workspace.id, message=message,
    )


async def _create_and_start_experiment_for_item(db: AsyncSession, item):
    """Create the Experiment row from an approved kind="experiment" item's
    payload and start it (baseline freeze + overlay). On success the item
    flips to ``executing`` with the experiment as its execution root; a
    start failure (e.g. target deleted while awaiting approval) marks the
    item ``failed`` instead of raising — the review must not die on it."""
    from packages.core.experiments import ExperimentError, start_experiment
    from packages.core.models.experiment import Experiment

    payload = dict(item.payload or {})
    experiment = Experiment(
        entity_id=item.entity_id,
        workspace_id=item.workspace_id,
        proposal_item_id=item.id,
        hypothesis=str(payload.get("hypothesis") or ""),
        scope={
            "target_kind": payload.get("target_kind"),
            "target_id": payload.get("target_id"),
            "max_runs": payload.get("max_runs"),
            "duration_days": payload.get("duration_days") or 7,
        },
        success_metrics=payload.get("success_metrics") or {},
        guardrails=payload.get("guardrails") or {},
        overlay_patch=payload.get("overlay_patch") or {},
        status="pending",
    )
    db.add(experiment)
    await db.flush()
    try:
        await start_experiment(db, experiment)
    except ExperimentError as exc:
        logger.warning(
            "Strategist: experiment item %s failed to start: %s", item.id, exc,
        )
        item.status = ProposalItemStatus.FAILED
        item.finished_at = datetime.now(timezone.utc)
        decision = dict(item.decision or {})
        decision["start_error"] = str(exc)
        item.decision = decision
        experiment.status = "rolled_back"
        await db.flush()
        return None
    item.status = ProposalItemStatus.EXECUTING
    item.execution_root_id = experiment.id
    await db.flush()
    return experiment


async def _mirror_item_decisions(
    db: AsyncSession,
    *,
    review_id: str,
    task_ids: list[str],
    approved: bool,
    actor_id: Optional[str] = None,
    actor_kind: str = "user",
    batch_id: Optional[str] = None,
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    only_item_ids: Optional[list[str]] = None,
) -> None:
    """Mirror an approve/reject decision onto the review's proposal items.

    Runs off the review's ProposalRecord, NOT off the presence of tasks: a
    cohort made only of change / experiment items (no task rows at all) is
    a normal outcome and must still be resolved end-to-end. No-op when the
    review has no ProposalRecord (legacy / flag-off path), so pre-v2
    behavior is untouched.

    On approve the cohort's open HitlRequest (if any) is granted +
    consumed — the operator's card click IS the approval; on reject it is
    denied. The cohort request only ever covers kind="task" items, so it is
    left alone when this decision touched no tasks.

    ``only_item_ids`` narrows the non-task half of the cohort (the
    ``approve_selected`` path); ``None`` means every still-pending item.
    """
    from packages.core.proposals.service import decide_items, get_proposal_for_review

    record = await get_proposal_for_review(db, review_id)
    if record is None:
        return
    # Never pass ``None`` through: decide_items reads that as "every item of
    # the review", which would swallow the change/experiment items before
    # their own mirrors (and their per-item requests) ever run.
    selected_task_ids = list(task_ids or [])
    if approved:
        await decide_items(
            db,
            review_id=review_id,
            task_ids=selected_task_ids,
            decision="approved",
            actor_id=actor_id,
            execution_root_id=batch_id,
        )
    else:
        await decide_items(
            db,
            review_id=review_id,
            task_ids=selected_task_ids,
            decision="rejected",
            actor_id=actor_id,
            reason_code=reason_code or "OTHER",
            comment=reason,
        )

    from packages.core.governance.approvals import (
        consume_approval,
        deny_approval,
        find_requests_by_dedup,
        grant_approval,
    )
    from packages.core.proposals.constants import EXTERNAL_TASK_ACTION_KEY, TASK_ACTION_KEY

    if selected_task_ids:
        open_reqs = [
            r for r in await find_requests_by_dedup(
                db, entity_id=record.entity_id, dedup_key=f"operation:proposal:{record.id}",
            )
            if r.status in APPROVAL_LIVE_STATUSES
            and r.entity_id == record.entity_id
            and r.workspace_id == record.workspace_id
            and r.resource_kind == "proposal"
            and r.resource_id == record.id
            and r.action_key in {TASK_ACTION_KEY, EXTERNAL_TASK_ACTION_KEY}
        ]
        for req in open_reqs:
            if approved:
                if req.status == ApprovalStatus.PENDING:
                    await grant_approval(
                        db,
                        req,
                        by_user_id=actor_id,
                        via="chat_card",
                        authority_prechecked=actor_kind == "system",
                    )
                if req.status == ApprovalStatus.GRANTED:
                    await consume_approval(db, req)
            elif req.status == ApprovalStatus.PENDING:
                await deny_approval(db, req, by_user_id=actor_id, via="chat_card", reason=reason)

    # M13: experiment items ride the same cohort card. Approving the review
    # also approves its still-proposed experiment items (creating + starting
    # the Experiment and consuming their per-item requests); rejecting
    # closes them out with the same reason_code.
    await _mirror_experiment_items_on_cohort_decision(
        db,
        record=record,
        approved=approved,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )

    await _mirror_workflow_run_items_on_cohort_decision(
        db,
        record=record,
        approved=approved,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )

    # M10: configuration-change items ride the same cohort card.
    await _mirror_change_items_on_cohort_decision(
        db,
        record=record,
        approved=approved,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )


async def _mirror_workflow_run_items_on_cohort_decision(
    db: AsyncSession,
    *,
    record,
    approved: bool,
    actor_id: Optional[str] = None,
    actor_kind: str = "user",
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    only_item_ids: Optional[list[str]] = None,
) -> None:
    from packages.core.proposals.lifecycle import apply_non_task_cohort_decision
    from packages.core.services.proposal_workflow_runs import (
        ProposalWorkflowRunError,
        ProposalWorkflowRunConflict,
        dispatch_workflow_run_item,
        mark_workflow_run_item_conflict,
    )

    async def _dispatch(item) -> None:
        try:
            await dispatch_workflow_run_item(
                db,
                item_id=item.id,
                actor_id=actor_id if actor_kind == "user" else None,
            )
        except ProposalWorkflowRunConflict as exc:
            mark_workflow_run_item_conflict(item, exc)
        except ProposalWorkflowRunError as exc:
            item.status = ProposalItemStatus.FAILED
            item.finished_at = datetime.now(timezone.utc)
            decision = dict(item.decision or {})
            decision["dispatch_error"] = str(exc)
            item.decision = decision

    await apply_non_task_cohort_decision(
        db,
        record=record,
        kinds=(ProposalItemKind.WORKFLOW_RUN,),
        approved=approved,
        on_approved=_dispatch,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )


async def _mirror_experiment_items_on_cohort_decision(
    db: AsyncSession,
    *,
    record,
    approved: bool,
    actor_id: Optional[str] = None,
    actor_kind: str = "user",
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    only_item_ids: Optional[list[str]] = None,
) -> None:
    from packages.core.proposals.lifecycle import apply_non_task_cohort_decision

    async def _start(item) -> None:
        await _create_and_start_experiment_for_item(db, item)

    await apply_non_task_cohort_decision(
        db,
        record=record,
        kinds=(ProposalItemKind.EXPERIMENT,),
        approved=approved,
        on_approved=_start,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )


async def _mirror_change_items_on_cohort_decision(
    db: AsyncSession,
    *,
    record,
    approved: bool,
    actor_id: Optional[str] = None,
    actor_kind: str = "user",
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    only_item_ids: Optional[list[str]] = None,
) -> None:
    """Approving the cohort card also applies its pending change items
    (granting + consuming their per-item requests); rejecting denies them.

    The shared lifecycle owns decision + approval-request bookkeeping; this
    kind family supplies only its CAS-protected change executor.
    """
    from packages.core.proposals import CHANGE_KINDS, apply_change_item
    from packages.core.proposals.lifecycle import apply_non_task_cohort_decision

    async def _apply(item) -> None:
        # Only a person's id names who approved it; a system decision names nobody.
        await apply_change_item(db, item, approved_by=actor_id if actor_kind == "user" else None)

    await apply_non_task_cohort_decision(
        db,
        record=record,
        kinds=CHANGE_KINDS,
        approved=approved,
        on_approved=_apply,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )


# ── Approval ──────────────────────────────────────────────────────────

async def approve_proposal(
    db: AsyncSession,
    *,
    entity_id: str,
    review_id: str,
    only_task_ids: Optional[list[str]] = None,
    only_item_ids: Optional[list[str]] = None,
    actor_kind: str = "user",
    actor_id: Optional[str] = None,
) -> list[str]:
    """Approve a proposal cohort: its tasks AND its non-task items.

    Tasks with no predecessors flip to ``in_progress`` immediately, which
    starts their agent loop. Dependent tasks stay ``pending`` until their
    predecessors complete and ``workspace_operation_service`` releases them.
    ``only_task_ids`` lets the operator approve a subset (``[]`` = no tasks
    at all, ``None`` = every proposed task of the review); ``only_item_ids``
    does the same for the change / experiment items.

    Returns the task ids that moved — ``[]`` for an item-only cohort, which
    is a normal outcome, not a drift signal.
    """
    all_rows = await _find_proposed(db, entity_id, review_id, None)
    rows = (
        []
        if only_task_ids is not None and not only_task_ids
        else _selected_rows_with_required_dependencies(all_rows, only_task_ids)
    )
    from packages.core.proposals.approval_guard import ProposalApprovalBlocked, require_current_proposal_policy
    from packages.core.proposals.service import get_items_for_review, get_proposal_for_review

    record = await get_proposal_for_review(db, review_id)
    if record is not None:
        if record.entity_id != entity_id:
            raise ProposalApprovalBlocked("Proposal belongs to another account")
        selected_task_ids = {task.id for task in rows}
        selected_items = [item for item in await get_items_for_review(db, review_id)
            if item.status == ProposalItemStatus.PROPOSED and (
                (item.kind == ProposalItemKind.TASK and (item.payload or {}).get("task_id") in selected_task_ids)
                or (item.kind not in {ProposalItemKind.TASK, ProposalItemKind.HUMAN_REQUEST}
                    and (only_item_ids is None or item.id in only_item_ids)))]
        if selected_task_ids - {(item.payload or {}).get("task_id") for item in selected_items if item.kind == ProposalItemKind.TASK}:
            raise ProposalApprovalBlocked("Proposal Task approval binding is missing")
        await require_current_proposal_policy(db, record=record, items=selected_items,
            actor_id=actor_id, actor_kind=actor_kind)
    elif rows:
        raise ProposalApprovalBlocked("Proposal approval binding is missing")
    moved: list[str] = []
    batch_id: str | None = None
    if rows:
        batch_id = await _create_proposal_work_batch(db, rows, review_id=review_id)
    for t in rows:
        details = dict(t.details or {})
        if details.get("external_action"):
            from packages.core.proposals.external_authorization import (
                issue_proposal_external_authorization,
            )

            details["proposal_external_authorization"] = (
                issue_proposal_external_authorization(
                    t,
                    details=details,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                )
            )
        if batch_id:
            details["workspace_work_batch_id"] = batch_id
        dep_ids = dependency_ids_from_details(details)
        if dep_ids:
            details = await details_with_dependency_state(db, t, details)
        gate_status = str(details.get("dependency_status") or "completed")
        if dep_ids and gate_status != "completed":
            # ``pending`` is approved-but-not-started. It starts no run; the
            # dependency gate releases it to ``in_progress`` later.
            next_status = "pending"
        else:
            # update_task() stages the Task's agent-loop start intent in the
            # same transaction as the transition to in_progress.
            next_status = "in_progress"
        # Apply details first so the status-transition ledger event sees the
        # work-batch root (update_task re-applies the same dict afterwards).
        t.details = details
        if actor_kind == "user" and actor_id:
            record_manual_task_execution(t, user_id=actor_id, action="proposal_approval")
            details = t.details
        await update_task(db, t.id, entity_id, status=next_status, details=details)
        moved.append(t.id)
        from packages.core.ledger.adapters import record_proposal_item_decision
        await record_proposal_item_decision(
            db, t, review_id=review_id, approved=True, batch_id=batch_id,
            actor_kind=actor_kind, actor_id=actor_id,
        )
    if moved:
        await _record_proposal_approval_activity(
            db,
            tasks=rows,
            review_id=review_id,
            task_ids=moved,
            batch_id=batch_id,
        )
    # M7: mirror the decision onto proposal_items (v2 reviews only). Runs
    # unconditionally — a cohort can be items-only, and then there is no
    # task row to hang the decision off.
    await _mirror_item_decisions(
        db,
        review_id=review_id,
        task_ids=moved,
        approved=True,
        actor_id=actor_id,
        actor_kind=actor_kind,
        batch_id=batch_id,
        only_item_ids=only_item_ids,
    )
    return moved


async def reject_proposal(
    db: AsyncSession,
    *,
    entity_id: str,
    review_id: str,
    only_task_ids: Optional[list[str]] = None,
    only_item_ids: Optional[list[str]] = None,
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    actor_kind: str = "user",
    actor_id: Optional[str] = None,
) -> list[str]:
    """Reject a proposal cohort: its tasks AND its non-task items.

    ``only_task_ids`` / ``only_item_ids`` follow ``approve_proposal``'s
    convention (``[]`` = none of that half, ``None`` = all of it).
    """
    rows = (
        []
        if only_task_ids is not None and not only_task_ids
        else await _find_proposed(db, entity_id, review_id, only_task_ids)
    )
    cancelled: list[str] = []
    for t in rows:
        details = dict(t.details or {})
        if reason:
            details["rejection_reason"] = reason
        if reason_code:
            details["rejection_reason_code"] = reason_code
        await update_task(
            db, t.id, entity_id,
            status="cancelled", details=details,
            cancel_source=CancelSource.PROPOSAL.value,
        )
        cancelled.append(t.id)
        from packages.core.ledger.adapters import record_proposal_item_decision
        await record_proposal_item_decision(
            db, t, review_id=review_id, approved=False,
            actor_kind=actor_kind, actor_id=actor_id, reason=reason,
            reason_code=reason_code,
        )
    # M7: mirror the decision onto proposal_items (v2 reviews only). Runs
    # unconditionally so an items-only cohort is closed out too.
    await _mirror_item_decisions(
        db,
        review_id=review_id,
        task_ids=cancelled,
        approved=False,
        actor_id=actor_id,
        actor_kind=actor_kind,
        reason=reason,
        reason_code=reason_code,
        only_item_ids=only_item_ids,
    )
    return cancelled


SUPERSEDE_REASON_CODE = "SUPERSEDED"
SUPERSEDE_REASON = (
    "Superseded: a newer Strategist review was requested before this "
    "proposal was decided."
)


async def list_open_proposals(db: AsyncSession, workspace_id: str) -> list[Task]:
    """Proposal tasks still awaiting an operator decision."""
    from packages.core.strategist.context import _open_proposed_tasks

    return await _open_proposed_tasks(db, workspace_id)


async def supersede_open_proposals(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    actor_id: Optional[str] = None,
) -> dict:
    """Reject every undecided proposal so a fresh review can replace them.

    Used by the explicit two-step chat flow: the operator is told what is
    open, says "replace them", and the second tool call lands here. The
    rejection rides the normal path (task cancelled, ledger fact, proposal
    items closed) with ``reason_code='SUPERSEDED'`` so the decision is
    audited — but that code is excluded from the learning loop, because
    "something newer arrived" is not a judgement about the proposal.
    """
    from packages.core.strategist.context import _open_proposed_items

    return await close_open_proposals(
        db,
        entity_id=entity_id,
        open_tasks=await list_open_proposals(db, workspace_id),
        open_items=await _open_proposed_items(db, workspace_id),
        reason=SUPERSEDE_REASON,
        reason_code=SUPERSEDE_REASON_CODE,
        actor_kind="user",
        actor_id=actor_id,
    )


EXPIRE_REASON_CODE = "EXPIRED"
EXPIRE_REASON = "Expired: nobody decided on this proposal in time."
STALE_REVISE_REASON = (
    "Superseded: the proposal went undecided, so a later review replaced it."
)
# An undecided cohort blocks autonomous reviews only this long; after it a
# scheduled review may run once per window and replace it.
STALE_COHORT_REVISE_AFTER = timedelta(hours=72)
REPORT_META_KEY = "review_report"
REPORT_REPEAT_WINDOW = timedelta(hours=24)


async def close_open_proposals(
    db: AsyncSession,
    *,
    entity_id: str,
    open_tasks: list[Task],
    open_items: list[dict] | None,
    reason: str,
    reason_code: str,
    actor_kind: str,
    actor_id: Optional[str] = None,
) -> dict:
    """Reject every open cohort (its tasks and non-task items) with one reason."""
    review_ids: set[str] = set()
    for task in open_tasks:
        details = task.details if isinstance(task.details, dict) else {}
        if details.get("strategist_review_id"):
            review_ids.add(str(details["strategist_review_id"]))
    for item in open_items or []:
        if item.get("review_id"):
            review_ids.add(str(item["review_id"]))

    rejected: list[str] = []
    for review_id in sorted(review_ids):
        rejected.extend(await reject_proposal(
            db,
            entity_id=entity_id,
            review_id=review_id,
            reason=reason,
            reason_code=reason_code,
            actor_kind=actor_kind,
            actor_id=actor_id,
        ))
    if review_ids and actor_kind == "system":
        await _close_proposal_cards(
            db, entity_id=entity_id, review_ids=review_ids, reason_code=reason_code,
        )
    return {
        "rejected_task_ids": rejected,
        "review_ids": sorted(review_ids),
        "reason_code": reason_code,
    }


async def _close_proposal_cards(
    db: AsyncSession, *, entity_id: str, review_ids: set[str], reason_code: str,
) -> None:
    """Close the decision cards of cohorts the system closed.

    Uses the card resolution the chat already shows for an unanswered card
    (``expired``), so no client change is needed; the reason says why.
    """
    from packages.core.workspace_chat.service import resolve_pending_action

    messages = list((await db.execute(
        select(Message)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.entity_id == entity_id,
            Message.resolved_at.is_(None),
            Message.pending_action["kind"].as_string() == PendingActionKind.APPROVE_PROPOSALS.value,
            Message.pending_action["review_id"].as_string().in_(sorted(review_ids)),
        )
    )).scalars().all())
    for msg in messages:
        await resolve_pending_action(
            db,
            message_id=msg.id,
            user_id=None,
            resolution={"choice": "expired", "reason": reason_code.lower()},
        )


def open_cohort_opened_at(open_tasks: list[Task], open_items: list[dict] | None) -> datetime | None:
    """When the oldest still-open proposal was made."""
    stamps = [task.created_at for task in open_tasks if task.created_at] + [
        item["created_at"] for item in open_items or [] if item.get("created_at")
    ]
    if not stamps:
        return None
    oldest = min(stamps)
    return oldest if oldest.tzinfo else oldest.replace(tzinfo=timezone.utc)


def _limit_to_telling(proposal: Proposal) -> None:
    """What a review may still do while a decision or a batch of work is open."""
    proposal.tasks = []
    proposal.experiments = []
    proposal.workflow_runs = []
    proposal.automation_changes = []
    proposal.workflow_changes = []
    proposal.goal_changes = []


async def _checked_report(
    db: AsyncSession,
    workspace: Workspace,
    proposal: Proposal,
    ctx,
) -> ProposedReport | None:
    """The report to tell, if what it cites exists and someone does not know yet."""
    from packages.core.services.workspace_autonomy import workspace_speaks_unprompted

    report = proposal.report
    if report is None or not getattr(ctx, "watch_enabled", False):
        return None
    if not workspace_speaks_unprompted(workspace, urgency=report.importance):
        return None
    situations = {str(item.get("id")): item for item in getattr(ctx, "attention_items", None) or []}
    attention_ids = [item_id for item_id in report.attention_item_ids if item_id in situations]
    task_ids = list((await db.execute(
        select(Task.id).where(
            Task.id.in_(report.task_ids or [""]),
            Task.entity_id == workspace.entity_id,
            Task.workspace_id == workspace.id,
        )
    )).scalars().all())
    recent_reports = (await db.execute(
        select(Message.meta)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.workspace_id == workspace.id,
            Message.message_kind == "agent_update",
            Message.created_at >= datetime.now(timezone.utc) - REPORT_REPEAT_WINDOW,
        )
    )).scalars().all()
    reported_tasks = {
        task_id
        for meta in recent_reports if isinstance(meta, dict)
        for task_id in (meta.get(REPORT_META_KEY) or {}).get("task_ids") or ()
    }
    # A Task whose open situation people already know about (the question it
    # asked, its blocked outcome) is not news either.
    known_tasks = {
        str((item.get("evidence") or {}).get("task_id"))
        for item in situations.values() if item.get("told") and (item.get("evidence") or {}).get("task_id")
    }
    untold = [item_id for item_id in attention_ids if not situations[item_id].get("told")]
    fresh_tasks = [task_id for task_id in task_ids if task_id not in reported_tasks | known_tasks]
    if not untold and not fresh_tasks:
        return None
    return report.model_copy(update={"attention_item_ids": attention_ids, "task_ids": task_ids})


async def _post_review_report(
    db: AsyncSession,
    workspace: Workspace,
    report: ProposedReport,
    *,
    review_id: str,
) -> None:
    """Tell it in Workspace chat with the review's receipt; what it cites counts as told."""
    from packages.core.models.attention import AttentionItem

    message = await chat_service.post_message(
        db,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        body=report.text,
        message_kind="agent_update",
        author_kind="agent",
        meta={REPORT_META_KEY: {
            "review_id": review_id,
            "importance": report.importance,
            "attention_item_ids": report.attention_item_ids,
            "task_ids": report.task_ids,
        }},
        publish_event=False,
    )
    chat_service.queue_workspace_chat_message_event_after_commit(
        db, entity_id=workspace.entity_id, workspace_id=workspace.id, message=message,
    )
    if report.attention_item_ids:
        now = datetime.now(timezone.utc)
        for item in (await db.execute(
            select(AttentionItem).where(
                AttentionItem.id.in_(report.attention_item_ids),
                AttentionItem.workspace_id == workspace.id,
            )
        )).scalars().all():
            item.told_stage = max(item.stage, item.told_stage or 0)
            item.told_at = now
            # This review already looked at it: no need to wake another.
            item.considered_stage = max(item.stage, item.considered_stage or 0)


async def _notify_review_report(workspace: Workspace, report: ProposedReport, *, review_id: str) -> None:
    """Reach people outside the chat, through their own notification settings."""
    try:
        from packages.core.database import async_session
        from packages.core.services.account_incident_delivery import _workspace_owner_ids
        from packages.core.services.notify import notify

        async with async_session() as db:
            recipients = await _workspace_owner_ids(db, workspace.id, datetime.now(timezone.utc))
        for user_id in dict.fromkeys(recipients):
            await notify(
                entity_id=workspace.entity_id,
                user_id=user_id,
                type="workspace_report",
                title=workspace.name,
                body=report.text,
                link=f"/workspaces/{workspace.id}",
                severity="info",
                workspace_id=workspace.id,
                idempotency_key=f"review-report:{review_id}:{user_id}",
            )
    except Exception:
        logger.warning("Review report notice failed for workspace %s", workspace.id, exc_info=True)


def _proposal_has_items(proposal) -> bool:
    return any((
        proposal.tasks, proposal.human_requests, proposal.experiments,
        proposal.workflow_runs, proposal.automation_changes,
        proposal.workflow_changes, proposal.goal_changes,
    ))


async def set_proposal_auto_approval(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    enabled: bool,
    changed_by: str | None = None,
) -> Workspace:
    """Compatibility setter for the canonical internal-Task standing grant."""
    from packages.core.governance.proposal_approval import set_proposal_approval_actions
    from packages.core.proposals.constants import TASK_ACTION_KEY

    workspace = await set_proposal_approval_actions(
        db,
        entity_id=entity_id,
        workspace_id=workspace_id,
        action_keys=(TASK_ACTION_KEY,),
        enabled=enabled,
        changed_by=changed_by,
    )

    settings = dict(workspace.settings or {})
    raw_strategist_settings = settings.get(_STRATEGIST_SETTINGS_KEY)
    strategist_settings = (
        dict(raw_strategist_settings)
        if isinstance(raw_strategist_settings, dict)
        else {}
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    if enabled:
        strategist_settings["auto_approve_proposals_set_at"] = now_iso
        if changed_by:
            strategist_settings["auto_approve_proposals_set_by"] = changed_by
    else:
        strategist_settings["auto_approve_proposals_disabled_at"] = now_iso
        if changed_by:
            strategist_settings["auto_approve_proposals_disabled_by"] = changed_by
    settings[_STRATEGIST_SETTINGS_KEY] = strategist_settings
    workspace.settings = settings

    try:
        from packages.core.services.workspace_service import record_activity

        await record_activity(
            db,
            workspace_id,
            entity_id,
            event_type="strategist_proposal.auto_approval_enabled" if enabled else "strategist_proposal.auto_approval_disabled",
            summary=(
                "Strategist proposals will be approved automatically."
                if enabled
                else "Strategist proposal auto-approval was disabled."
            ),
            details={
                "auto_approve_proposals": bool(enabled),
                "changed_by": changed_by,
            },
            user_id=changed_by,
        )
    except Exception:
        logger.debug("Strategist: failed to record proposal auto-approval setting activity", exc_info=True)

    await db.flush()
    return workspace


async def _find_proposed(
    db: AsyncSession, entity_id: str, review_id: str,
    only_task_ids: Optional[list[str]],
) -> list[Task]:
    stmt = select(Task).where(
        Task.entity_id == entity_id,
        Task.status == TaskStatus.PROPOSED,
        Task.details["strategist_review_id"].astext == review_id,
    )
    if only_task_ids:
        stmt = stmt.where(Task.id.in_(only_task_ids))
    stmt = stmt.order_by(Task.created_at.asc(), Task.id.asc())
    return list((await db.execute(stmt)).scalars().all())


def _selected_rows_with_required_dependencies(
    rows: list[Task],
    only_task_ids: Optional[list[str]],
) -> list[Task]:
    """Return selected proposal tasks plus same-review prerequisite tasks.

    Operator selection should not create an impossible work wave. If the user
    approves a downstream task, the strategist-owned prerequisites from the
    same proposal cohort are approved with it.
    """
    if not only_task_ids:
        return rows

    by_id = {task.id: task for task in rows}
    selected: set[str] = {task_id for task_id in only_task_ids if task_id in by_id}
    stack = list(selected)
    while stack:
        task_id = stack.pop()
        task = by_id.get(task_id)
        if task is None:
            continue
        for dep_id in dependency_ids_from_details(task.details):
            if dep_id not in by_id or dep_id in selected:
                continue
            selected.add(dep_id)
            stack.append(dep_id)
    return [task for task in rows if task.id in selected]


async def _resolve_fulfilled_starter_document_proposals(
    db: AsyncSession,
    workspace: Workspace,
    ctx,
) -> dict:
    """Mark setup-owned starter knowledge proposals obsolete once docs exist."""
    fulfilled_keys = {
        str(net.get("starter_task_key"))
        for net in getattr(ctx, "knowledge_nets", []) or []
        if net.get("starter_task_key")
        and (
            str(net.get("starter_document_status") or "").lower() == "ready"
            or int(net.get("document_count") or 0) > 0
        )
    }
    if not fulfilled_keys:
        return {"task_ids": [], "review_ids": []}

    candidates = list((await db.execute(
        select(Task).where(
            Task.workspace_id == workspace.id,
            Task.entity_id == workspace.entity_id,
            Task.status == TaskStatus.PROPOSED,
        )
    )).scalars().all())
    rows = [
        task for task in candidates
        if str((task.details or {}).get("strategist_task_key") or "") in fulfilled_keys
    ]
    if not rows:
        return {"task_ids": [], "review_ids": []}

    task_ids: list[str] = []
    review_ids = {
        str((task.details or {}).get("strategist_review_id"))
        for task in rows
        if (task.details or {}).get("strategist_review_id")
    }
    reason = "Obsolete: workspace setup already generated the starter knowledge document."
    for task in rows:
        details = dict(task.details or {})
        details["obsolete_reason"] = "fulfilled_by_workspace_starter_document"
        details["rejection_reason"] = reason
        await update_task(
            db,
            task.id,
            workspace.entity_id,
            status="cancelled",
            details=details,
        )
        task_ids.append(task.id)

    if review_ids:
        await _sync_proposal_cards_after_starter_cleanup(
            db,
            workspace,
            review_ids=review_ids,
            obsolete_task_ids=set(task_ids),
        )
    return {"task_ids": task_ids, "review_ids": sorted(review_ids)}


async def _sync_proposal_cards_after_starter_cleanup(
    db: AsyncSession,
    workspace: Workspace,
    *,
    review_ids: set[str],
    obsolete_task_ids: set[str],
) -> None:
    candidate_messages = list((await db.execute(
        select(Message)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.workspace_id == workspace.id,
            Conversation.entity_id == workspace.entity_id,
            Message.resolved_at.is_(None),
            Message.pending_action.isnot(None),
        )
    )).scalars().all())
    messages = [
        msg for msg in candidate_messages
        if isinstance(msg.pending_action, dict)
        and msg.pending_action.get("kind") == PendingActionKind.APPROVE_PROPOSALS
        and str(msg.pending_action.get("review_id") or "") in review_ids
    ]
    if not messages:
        return

    referenced_ids: set[str] = set()
    for msg in messages:
        action = msg.pending_action if isinstance(msg.pending_action, dict) else {}
        referenced_ids.update(str(task_id) for task_id in action.get("task_ids") or [])

    if referenced_ids:
        remaining_rows = list((await db.execute(
            select(Task).where(
                Task.entity_id == workspace.entity_id,
                Task.workspace_id == workspace.id,
                Task.id.in_(referenced_ids - obsolete_task_ids),
                Task.status == TaskStatus.PROPOSED,
            )
        )).scalars().all())
    else:
        remaining_rows = []
    by_id = {task.id: task for task in remaining_rows}

    now = datetime.now(timezone.utc)
    for msg in messages:
        action = dict(msg.pending_action or {})
        original_ids = [str(task_id) for task_id in action.get("task_ids") or []]
        remaining = [by_id[task_id] for task_id in original_ids if task_id in by_id]
        removed_count = len([task_id for task_id in original_ids if task_id in obsolete_task_ids])
        if not removed_count:
            continue

        if remaining:
            kept_ids = {task.id for task in remaining}
            action["task_ids"] = [task.id for task in remaining]
            action["task_titles"] = [task.title for task in remaining]
            if isinstance(action.get("tasks"), list):
                action["tasks"] = _prune_proposal_task_entries(action["tasks"], kept_ids)
            # The combinations named the removed decisions; rebuild them.
            for key in ("option_details", "recommendation"):
                action.pop(key, None)
            action.update(_proposal_combination_options(action))
            msg.pending_action = action
            msg.meta = _prune_proposal_meta(msg.meta, kept_ids)
            msg.refs = [{"type": "task", "id": task.id} for task in remaining]
            msg.content = _proposal_card_content_after_starter_cleanup(
                remaining,
                removed_count=removed_count,
            )
        else:
            msg.resolved_at = now
            msg.resolution = {
                "choice": "runtime_obsolete",
                "note": "Workspace setup generated the starter knowledge documents.",
            }
            msg.refs = [
                ref for ref in (msg.refs or [])
                if not (isinstance(ref, dict) and ref.get("id") in obsolete_task_ids)
            ]


def _prune_proposal_task_entries(entries: list, kept_ids: set[str]) -> list:
    """Drop structured card entries whose task was retired."""
    return [
        entry for entry in entries
        if isinstance(entry, dict) and str(entry.get("task_id")) in kept_ids
    ]


def _prune_proposal_meta(meta: Optional[dict], kept_ids: set[str]) -> Optional[dict]:
    """Keep ``meta["proposal"]["tasks"]`` in step with the surviving tasks."""
    if not isinstance(meta, dict):
        return meta
    payload = meta.get("proposal")
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        return meta
    updated = dict(meta)
    updated["proposal"] = {
        **payload,
        "tasks": _prune_proposal_task_entries(payload["tasks"], kept_ids),
    }
    return updated


def _proposal_card_content_after_starter_cleanup(
    remaining_tasks: list[Task],
    *,
    removed_count: int,
) -> str:
    lines = [
        "Strategist proposal updated: workspace setup already generated "
        f"{removed_count} starter knowledge document task(s).",
    ]
    if remaining_tasks:
        lines.append("")
        lines.append("Remaining task(s) for operator review:")
        for task in remaining_tasks:
            lines.append(f"  - {task.title}")
    return "\n".join(lines)


# ── Internals ─────────────────────────────────────────────────────────

def _enforce_allowlists(
    proposal: Proposal, allowed_service_keys: list[str],
) -> None:
    allowed = set(allowed_service_keys)
    for t in proposal.tasks:
        if t.owner_service_key not in allowed:
            raise StrategistError(
                f"Strategist proposed task {t.title!r} with owner_service_key="
                f"{t.owner_service_key!r}, not in workspace allowlist {sorted(allowed)}"
            )
        bad = [k for k in t.delegate_service_keys if k not in allowed]
        if bad:
            raise StrategistError(
                f"Strategist proposed task {t.title!r} with unknown "
                f"delegate_service_keys: {bad}"
            )


def _suppress_starter_document_proposals(proposal: Proposal, ctx) -> None:
    """Drop proposed tasks already covered by setup starter-doc generation."""
    reserved_keys = {
        str(net.get("starter_task_key"))
        for net in getattr(ctx, "knowledge_nets", []) or []
        if net.get("starter_task_key")
        and str(net.get("starter_document_status") or "").lower()
        in {"scheduled", "generating", "ready"}
    }
    if not reserved_keys:
        return

    kept = []
    dropped = []
    for task in proposal.tasks:
        key = _proposal_task_key(task.task_key or task.title)
        if key in reserved_keys:
            dropped.append(task)
            continue
        kept.append(task)
    if not dropped:
        return

    kept_keys = {task.task_key for task in kept if task.task_key}
    for task in kept:
        task.depends_on_task_keys = [
            key for key in task.depends_on_task_keys
            if key in kept_keys
        ]
    proposal.tasks = kept
    names = ", ".join(task.title for task in dropped[:3])
    suffix = "" if len(dropped) <= 3 else f" and {len(dropped) - 3} more"
    proposal.notes = _append_note(
        proposal.notes,
        "Skipped setup-owned starter knowledge proposal(s) already "
        f"scheduled/generated by workspace setup: {names}{suffix}.",
    )


_META_LEARNING_PATTERN = re.compile(
    r"(?i)\b(write|record|document|capture|consolidate|update|summari[sz]e)\b"
    r".{0,40}\b(learnings?|lessons learned|workspace memory|"
    r"LEARNINGS\.md|MEMORY\.md|STATE\.md)\b"
)
_MEMORY_DOC_PATTERN = re.compile(r"(?i)\b(?:LEARNINGS|MEMORY)\.md\b")


def _is_meta_learning_task(task: ProposedTask) -> bool:
    """True when a proposed task is meta/bookkeeping work about learnings.

    Conservative on purpose: a workspace legitimately producing
    educational/learning *content* must not be caught. Suppress only when
    BOTH hold:
      (a) the title/description matches a meta-writing pattern (verb +
          learnings/memory-doc object) or the title names LEARNINGS.md /
          MEMORY.md directly; AND
      (b) the task has no goal linkage — a real learning-content business
          task would carry `estimated_impact.goal_id`.
    Learnings already flow through the automatic learning pipeline
    (runtime evidence → learning candidates → operator resolve → memory
    apply), so they must never become proposed tasks.
    Goal scoring is a measurement gap, not LEARNINGS.md bookkeeping, even
    when it has no single goal_id and its description mentions evidence.
    """
    if _is_goal_scoring_work(task):
        return False
    impact = task.estimated_impact
    if impact is not None and impact.goal_id:
        return False
    text = f"{task.title}\n{task.description or ''}"
    if _META_LEARNING_PATTERN.search(text):
        return True
    return bool(_MEMORY_DOC_PATTERN.search(task.title))


def _suppress_meta_learning_proposals(proposal: Proposal) -> None:
    """Drop meta/bookkeeping learning tasks the learning pipeline owns."""
    kept = []
    dropped = []
    for task in proposal.tasks:
        if _is_meta_learning_task(task):
            dropped.append(task)
            continue
        kept.append(task)
    if not dropped:
        return

    kept_keys = {task.task_key for task in kept if task.task_key}
    for task in kept:
        task.depends_on_task_keys = [
            key for key in task.depends_on_task_keys
            if key in kept_keys
        ]
    proposal.tasks = kept
    titles = ", ".join(task.title for task in dropped[:3])
    suffix = "" if len(dropped) <= 3 else f" and {len(dropped) - 3} more"
    logger.info(
        "Strategist: suppressed %d meta/bookkeeping task proposal(s): %s%s",
        len(dropped),
        titles,
        suffix,
    )
    proposal.notes = _append_note(
        proposal.notes,
        f"Suppressed {len(dropped)} meta/bookkeeping task(s) — learnings are "
        "recorded automatically by the learning pipeline, not via proposed "
        f"tasks: {titles}{suffix}.",
    )


_DUPLICATE_COMPLETED_WORK_WINDOW = timedelta(hours=12)
_DUPLICATE_TITLE_COVERAGE = 0.8
_DUPLICATE_TITLE_OVERLAP = 3
_TITLE_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "for", "of", "to", "with", "on", "in",
    "from", "by", "at", "as", "is", "are", "be", "this", "that", "vs",
})
_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _task_title_tokens(title: str | None) -> set[str]:
    return {
        tok for tok in _TITLE_TOKEN_RE.findall((title or "").lower())
        if tok not in _TITLE_STOPWORDS and len(tok) > 1
    }


def _completed_work_title_coverage(
    proposed: set[str],
    completed: set[str],
) -> tuple[float, int]:
    if not proposed:
        return 0.0, 0
    overlap = proposed & completed
    return len(overlap) / len(proposed), len(overlap)


def _task_completion_time(task) -> datetime | None:
    for attr in ("completed_at", "updated_at", "created_at"):
        value = getattr(task, attr, None)
        if value is None:
            continue
        if getattr(value, "tzinfo", None) is None:
            value = value.replace(tzinfo=timezone.utc)
        return value
    return None


def _recent_completed_tasks(ctx) -> list:
    seen: set[object] = set()
    out: list = []

    def _add(task, *, require_completed: bool) -> None:
        tid = getattr(task, "id", None) or id(task)
        if tid in seen:
            return
        if require_completed:
            status = getattr(task, "status", None)
            status_value = str(getattr(status, "value", status) or "").lower()
            if status_value != TaskStatus.COMPLETED:
                return
        seen.add(tid)
        out.append(task)

    for task in getattr(ctx, "recent_tasks", None) or []:
        _add(task, require_completed=True)
    outcomes = getattr(ctx, "recent_proposal_outcomes", None) or {}
    for task in outcomes.get("completed") or []:
        _add(task, require_completed=False)
    return out


def _suppress_capability_recovery_duplicates(proposal: Proposal, ctx) -> None:
    """A configuration wait belongs to the original Task, not a new attempt.

Only suppress tasks requiring the same unavailable capability on the same
owner, without a capable selected delegate. Drop their dependent proposals
too; removing dependency edges would otherwise manufacture runnable work.
"""
    from packages.core.services.task_capability_recovery import current_capability_blocker

    waiting = []
    execution_snapshot = getattr(ctx, "execution_snapshot", None) or {}
    if execution_snapshot:
        # Use the same Task-owned occurrence and current Agent scope supplied
        # to the model, not an independent read of historical failure details.
        for fact in execution_snapshot.get("tasks", []):
            blocker = fact.get("current_blocker") or {}
            if (blocker.get("source_task_id") != fact.get("task_id")
                or blocker.get("scope_status") != "still_missing"):
                continue
            for agent in blocker.get("affected_agents", []):
                if agent.get("service_key"):
                    waiting.append((agent["service_key"], set(blocker.get("current_missing_capabilities") or ())))
    else:
        for task in getattr(ctx, "recent_tasks", ()) or ():
            blocker = current_capability_blocker(task)
            if blocker:
                waiting.append((task.owner_service_key, set(blocker.get("missing_capabilities") or ())))
    if not waiting:
        return
    snapshots = getattr(ctx, "service_capabilities", {}) or {}
    dropped_keys = set()
    dropped_ids = set()
    for task in proposal.tasks:
        requirements = set(task.required_capabilities or ())
        selected = {task.owner_service_key, *(task.delegate_service_keys or ())}
        available = set()
        for key in selected:
            snapshot = snapshots.get(key)
            if snapshot is not None:
                available.update(
                    snapshot.get("capability_ids", ()) if isinstance(snapshot, dict)
                    else snapshot.capability_ids
                )
        if any(
            task.owner_service_key == blocked_owner
            and (requirements & missing) - available
            for blocked_owner, missing in waiting
        ):
            dropped_ids.add(id(task))
            if task.task_key:
                dropped_keys.add(task.task_key)
    while True:
        dependents = [task for task in proposal.tasks if id(task) not in dropped_ids
                      and set(task.depends_on_task_keys or ()) & dropped_keys]
        if not dependents:
            break
        for task in dependents:
            dropped_ids.add(id(task))
            if task.task_key:
                dropped_keys.add(task.task_key)
    if dropped_ids:
        proposal.tasks = [task for task in proposal.tasks if id(task) not in dropped_ids]
        proposal.notes = _append_note(
            proposal.notes,
            "Existing tasks are waiting for Agent configuration. Resolve their configuration requests and continue those tasks instead of creating duplicate recovery work.",
        )


_OPEN_TASK_STATUSES = frozenset({
    TaskStatus.IN_PROGRESS.value,
    TaskStatus.WAITING_ON_CUSTOMER.value,
    TaskStatus.BLOCKED.value,
    TaskStatus.ON_HOLD.value,
})
_STALLED_TASK_STATUSES = frozenset({
    TaskStatus.WAITING_ON_CUSTOMER.value,
    TaskStatus.BLOCKED.value,
    TaskStatus.ON_HOLD.value,
})
# Words that say what to do or point at "the task" rather than naming its
# subject. A recovery item rarely repeats the original verb ("Write the growth
# brief" → "Recover the existing growth brief task"), so compare subjects.
_GENERIC_TASK_WORDS = frozenset({
    "write", "draft", "create", "produce", "prepare", "make", "build",
    "generate", "finish", "complete", "deliver", "delivery", "task", "tasks",
    "existing", "original", "current", "previous", "new",
})
_FOLLOW_UP_INTENT_RE = re.compile(
    r"\b(?:recover\w*|retr(?:y|ies|ied|ying)|re-?run\w*|repair\w*|unblock\w*"
    r"|unstick\w*|resum(?:e|es|ed|ing)|restart\w*|reviv\w*|rescu\w*|salvag\w*"
    r"|chas(?:e|es|ed|ing)|nudg\w*|follow[\s-]?up\w*|re-?ask\w*|verif\w*"
    r"|stalled|stuck)\b",
    re.IGNORECASE,
)
_FOLLOW_UP_SUBJECT_COVERAGE = 0.6


def _subject_tokens(tokens: set[str]) -> set[str]:
    """Title words that name the subject, singularised ("tickets" = "ticket")."""
    return {
        token[:-1] if len(token) > 3 and token.endswith("s") else token
        for token in tokens - _GENERIC_TASK_WORDS
    }


def _open_workspace_tasks(ctx) -> dict[str, dict]:
    """Task id → title/status/waiting for every open Task the review can see.

    The Workspace-wide open Task read is the primary source; the execution
    snapshot and stalled work batches add wait facts they observed.
    """
    open_tasks: dict[str, dict] = {}

    def add(task_id, title, status, waiting) -> None:
        status = str(status or "")
        if not task_id or not (status in _OPEN_TASK_STATUSES or waiting):
            return
        entry = open_tasks.setdefault(str(task_id), {
            "title": str(title or ""), "status": status, "waiting_on_human": False,
        })
        entry["title"] = entry["title"] or str(title or "")
        entry["status"] = entry["status"] or status
        entry["waiting_on_human"] = entry["waiting_on_human"] or bool(waiting)

    for row in getattr(ctx, "open_tasks", None) or []:
        if isinstance(row, dict):
            add(row.get("task_id"), row.get("title"), row.get("status"), row.get("waiting_on_human"))
    for fact in (getattr(ctx, "execution_snapshot", None) or {}).get("tasks", []):
        add(fact.get("task_id"), fact.get("title"), fact.get("task_status"),
            fact.get("waiting_on_human") or fact.get("observed_state") == "waiting_input")
    for batch in getattr(ctx, "work_batch_reconciliation", None) or []:
        rows = batch.get("stale_tasks") if isinstance(batch, dict) else None
        for row in rows or []:
            if isinstance(row, dict):
                add(row.get("task_id"), row.get("title"), row.get("status"), row.get("waiting_on_human"))
    return open_tasks


def _open_task_target(
    open_tasks: dict[str, dict], *, existing_task_id: str | None, title: str | None, text: str,
    follow_up: bool = False,
) -> str | None:
    """The open Task this proposed item acts on, if any.

    An explicit existing_task_id or a cited task id decides it. Otherwise an
    item that reads as a follow-up (recover, retry, unblock, verify, ...; every
    human request about an open Task's subject relays for it) acts on the open
    Task whose subject its title names, and any item whose title restates a
    stalled Task's title acts on that Task.
    """
    if existing_task_id and existing_task_id in open_tasks:
        return existing_task_id
    for task_id in open_tasks:
        if task_id in text:
            return task_id
    proposed = _task_title_tokens(title)
    proposed_subject = _subject_tokens(proposed)
    follow_up = follow_up or bool(_FOLLOW_UP_INTENT_RE.search(text))
    best: tuple[float, str] | None = None
    for task_id, task in open_tasks.items():
        tokens = _task_title_tokens(task["title"])
        overlap = tokens & proposed
        coverage = len(overlap) / max(len(tokens), 1)
        stalled = task["waiting_on_human"] or task["status"] in _STALLED_TASK_STATUSES
        if stalled and len(overlap) >= 2 and coverage >= _DUPLICATE_TITLE_COVERAGE:
            score = coverage
        elif follow_up:
            subject = _subject_tokens(tokens)
            shared = subject & proposed_subject
            score = len(shared) / len(subject) if subject else 0.0
            if len(shared) < min(2, len(subject)) or score < _FOLLOW_UP_SUBJECT_COVERAGE:
                continue
        else:
            continue
        if best is None or score > best[0]:
            best = (score, task_id)
    return best[1] if best else None


def _suppress_open_task_follow_ups(proposal: Proposal, ctx) -> None:
    """Repairing an open Task is an action on that Task, never a new Task.

    A new Task or human request that recovers, retries, chases, re-asks or
    verifies an open Task duplicates it, and its agent ends up re-asking the
    original Task's questions. Drop such items (and their dependents):

    * waiting on a person: its request card is already open; leave it.
    * blocked: queue a retry of the original Task (``retry_task_ids``), which
      the review performs itself; a technical failure is not the customer's.
    * in progress or on hold: the original Task already owns the work.
    """
    open_tasks = _open_workspace_tasks(ctx)
    if not open_tasks:
        return
    targeted: dict[str, str] = {}
    dropped_ids: set[int] = set()
    dropped_keys: set[str] = set()
    for task in proposal.tasks:
        target = _open_task_target(
            open_tasks, existing_task_id=getattr(task, "existing_task_id", None), title=task.title,
            text=" ".join(filter(None, (task.title, task.description, task.rationale))),
        )
        if target:
            targeted[target] = open_tasks[target]["title"]
            dropped_ids.add(id(task))
            if task.task_key:
                dropped_keys.add(task.task_key)
    while True:
        dependents = [task for task in proposal.tasks if id(task) not in dropped_ids
                      and set(task.depends_on_task_keys or ()) & dropped_keys]
        if not dependents:
            break
        for task in dependents:
            dropped_ids.add(id(task))
            if task.task_key:
                dropped_keys.add(task.task_key)
    kept_requests = []
    for request in proposal.human_requests:
        target = _open_task_target(
            open_tasks, existing_task_id=None, title=request.question,
            text=" ".join(filter(None, (request.question, request.context))), follow_up=True,
        )
        if target:
            targeted[target] = open_tasks[target]["title"]
        else:
            kept_requests.append(request)
    if not targeted:
        return
    proposal.tasks = [task for task in proposal.tasks if id(task) not in dropped_ids]
    proposal.human_requests = kept_requests
    waiting: dict[str, str] = {}
    retry: dict[str, str] = {}
    owned: dict[str, str] = {}
    for task_id, title in targeted.items():
        task = open_tasks[task_id]
        if task["waiting_on_human"]:
            waiting[task_id] = title
        elif task["status"] == TaskStatus.BLOCKED.value:
            retry[task_id] = title
        else:
            owned[task_id] = title
    proposal.retry_task_ids = list(dict.fromkeys([*proposal.retry_task_ids, *retry]))[:5]

    def titles(group: dict[str, str]) -> str:
        return "; ".join(title or task_id for task_id, title in list(group.items())[:3])

    logger.info(
        "Strategist: suppressed follow-up work for %d open task(s): waiting=%s retry=%s owned=%s",
        len(targeted), sorted(waiting), sorted(retry), sorted(owned),
    )
    if waiting:
        proposal.notes = _append_note(
            proposal.notes,
            f"Waiting on your answer in Need Input, so no new work was proposed for: {titles(waiting)}.",
        )
    if retry:
        proposal.notes = _append_note(
            proposal.notes,
            f"Blocked work is recovered on its own Task, not as a new Task: {titles(retry)}.",
        )
    if owned:
        proposal.notes = _append_note(
            proposal.notes,
            f"Already open, so no new work was proposed for: {titles(owned)}.",
        )


_MAX_AUTOMATIC_TASK_RETRIES = 2


async def _retry_blocked_original_tasks(
    db: AsyncSession, workspace: Workspace, task_ids: list[str],
) -> list:
    """Retry each blocked Task on that Task, without asking anyone.

    A technical failure is the platform's to recover, not the customer's. The
    retry runs the same retry path and safety checks as a manual retry (open
    delegated runs, dependencies, pinned inputs) with a system actor. A Task that is no longer blocked, has an open request,
    waits on its configuration review or on predecessor output, already used
    its automatic retries, or whose Workspace is not running automatically is
    left as it is. Returns prepared retries to dispatch after commit.
    """
    from packages.core.services.task_capability_recovery import current_capability_blocker
    from packages.core.services.task_retry_service import (
        AUTOMATIC_RETRY_COUNT_KEY,
        TaskRetryError,
        prepare_task_retry,
    )

    if workspace.status != "active":
        return []
    retried: list = []
    for task_id in task_ids:
        task = (await db.execute(
            select(Task)
            .where(
                Task.id == task_id,
                Task.entity_id == workspace.entity_id,
                Task.workspace_id == workspace.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if (
            task is None
            or task.status != TaskStatus.BLOCKED.value
            or current_capability_blocker(task) is not None
        ):
            continue
        details = task.details if isinstance(task.details, dict) else {}
        if int(details.get(AUTOMATIC_RETRY_COUNT_KEY) or 0) >= _MAX_AUTOMATIC_TASK_RETRIES:
            logger.warning("Strategist: blocked task %s already used its automatic retries", task.id)
            continue
        if dependency_ids_from_details(details) and (
            await details_with_dependency_state(db, task, details)
        ).get("dependency_status") != "completed":
            continue
        if await task_ids_with_open_human_requests(
            db, entity_id=workspace.entity_id, workspace_id=workspace.id, task_ids=[task.id],
        ):
            continue
        try:
            # A refused retry must leave no partial reset behind.
            async with db.begin_nested():
                retried.append(await prepare_task_retry(
                    db, task=task, user_id=None, user_label="Manor AI", automatic=True,
                ))
        except TaskRetryError as exc:
            logger.info("Strategist: blocked task %s is not safely retryable: %s", task.id, exc.detail)
    if retried:
        logger.info(
            "Strategist: retried %d blocked task(s): %s",
            len(retried), [result.task.id for result in retried],
        )
    return retried


async def _dispatch_automatic_task_retries(db: AsyncSession, retries: list) -> None:
    """Hand committed automatic retries to their runtime, as the Task retry API does."""
    from packages.core.services.realtime import broadcast_task_runtime_update
    from packages.core.services.task_retry_service import (
        dispatch_task_retry,
        mark_task_retry_dispatch_failed,
    )

    for result in retries:
        try:
            dispatch_task_retry(result)
        except Exception as exc:
            logger.warning("Strategist: automatic retry dispatch failed for task %s: %s", result.task.id, exc)
            try:
                await mark_task_retry_dispatch_failed(db, result=result, error=exc)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.error("Could not persist automatic retry dispatch failure: task=%s", result.task.id, exc_info=True)
        try:
            await broadcast_task_runtime_update(
                result.task.entity_id, task_id=result.task.id, workspace_id=result.task.workspace_id,
                event="task_retry_resolved",
            )
        except Exception:
            logger.debug("Strategist: retry broadcast failed for task %s", result.task.id, exc_info=True)


def _recent_completed_task_titles(ctx) -> list[tuple[set[str], datetime]]:
    window_start = datetime.now(timezone.utc) - _DUPLICATE_COMPLETED_WORK_WINDOW
    titles: list[tuple[set[str], datetime]] = []
    for task in _recent_completed_tasks(ctx):
        when = _task_completion_time(task)
        if when is None or when < window_start:
            continue
        tokens = _task_title_tokens(getattr(task, "title", None))
        if len(tokens) < _DUPLICATE_TITLE_OVERLAP:
            continue
        titles.append((tokens, when))
    return titles


def _is_duplicate_of_recent_completed_work(
    task: ProposedTask,
    completed_titles: list[tuple[set[str], datetime]],
) -> bool:
    proposed = _task_title_tokens(task.title)
    if len(proposed) < _DUPLICATE_TITLE_OVERLAP:
        return False
    for tokens, _when in completed_titles:
        coverage, overlap = _completed_work_title_coverage(proposed, tokens)
        if coverage >= _DUPLICATE_TITLE_COVERAGE and overlap >= _DUPLICATE_TITLE_OVERLAP:
            return True
    return False


def _suppress_duplicate_completed_work_proposals(proposal: Proposal, ctx) -> None:
    """Drop proposals that restate work completed in the last 12 hours.

    Missing Goal ``current_value`` is a measurement gap, not missing
    materials, so recently completed work must not be re-proposed just
    because Goals are still unscored.
    """
    completed_titles = _recent_completed_task_titles(ctx)
    if not completed_titles:
        return

    kept = []
    dropped = []
    for task in proposal.tasks:
        if _is_duplicate_of_recent_completed_work(task, completed_titles):
            dropped.append(task)
            continue
        kept.append(task)
    if not dropped:
        return

    kept_keys = {task.task_key for task in kept if task.task_key}
    for task in kept:
        task.depends_on_task_keys = [
            key for key in task.depends_on_task_keys
            if key in kept_keys
        ]
    proposal.tasks = kept
    titles = ", ".join(task.title for task in dropped[:3])
    suffix = "" if len(dropped) <= 3 else f" and {len(dropped) - 3} more"
    logger.info(
        "Strategist: suppressed %d duplicate completed-work task proposal(s): %s%s",
        len(dropped),
        titles,
        suffix,
    )
    proposal.notes = _append_note(
        proposal.notes,
        f"Suppressed {len(dropped)} duplicate completed-work task(s) — missing "
        "Goal current_value is a measurement gap, not missing materials: "
        f"{titles}{suffix}.",
    )


_GOAL_SCORING_TASK_KEY = "score_goals"


def _is_goal_scoring_work(task) -> bool:
    key = str(getattr(task, "task_key", None) or "").strip().lower()
    if key == _GOAL_SCORING_TASK_KEY:
        return True
    title = str(getattr(task, "title", None) or "").lower()
    return "score" in title and "goal" in title




def _append_note(existing: str | None, note: str, *, max_chars: int = 1500) -> str:
    text = f"{existing}\n\n{note}" if existing else note
    return text[:max_chars]


# ── Strategist template enforcement ───────────────────────────────────

async def _suppress_active_workflow_run_proposals(
    db: AsyncSession,
    workspace: Workspace,
    proposal: Proposal,
) -> None:
    """Drop fresh-run proposals for Flows that already have active work.

    The prompt tells the Strategist not to duplicate an active run, but this
    service-side guard makes the invariant deterministic when a model misses
    the instruction. Terminal attempts intentionally do not match: recovery
    or an explicitly justified rerun remains possible after work has settled.
    """
    proposed = list(getattr(proposal, "workflow_runs", None) or [])
    if not proposed:
        return

    from packages.core.services.workspace_flow_catalog import (
        workspace_blueprint_slug,
        workspace_flow_slug,
    )

    rows = list((await db.execute(
        select(WorkflowRun, WorkflowBinding)
        .join(WorkflowBinding, WorkflowBinding.id == WorkflowRun.binding_id)
        .where(
            WorkflowRun.entity_id == workspace.entity_id,
            WorkflowRun.workspace_id == workspace.id,
            WorkflowRun.status.in_(WORKFLOW_RUN_OPEN_STATUSES),
        )
        .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
    )).all())
    active_by_slug: dict[str, tuple[str, str]] = {}
    for run, binding in rows:
        workflow_slug = workspace_flow_slug(binding)
        if workflow_slug:
            active_by_slug.setdefault(workflow_slug, (run.id, run.status))
    if not active_by_slug:
        return

    installed_blueprint = workspace_blueprint_slug(workspace)
    kept = []
    suppressed: list[str] = []
    for item in proposed:
        ref = getattr(item, "workflow_ref", None)
        blueprint_slug = str(getattr(ref, "blueprint_slug", "") or "").strip()
        workflow_slug = str(getattr(ref, "workflow_slug", "") or "").strip()
        active = active_by_slug.get(workflow_slug)
        if (
            active is not None
            and installed_blueprint
            and blueprint_slug == installed_blueprint
        ):
            run_id, status = active
            suppressed.append(f"{workflow_slug} ({status} run {run_id})")
            continue
        kept.append(item)

    if suppressed:
        proposal.workflow_runs = kept
        proposal.notes = _append_note(
            proposal.notes,
            "Suppressed duplicate Workflow run proposal(s) because work is "
            "already active: " + "; ".join(suppressed) + ".",
        )


async def _suppress_tasks_on_active_run_projects(
    db: AsyncSession,
    workspace: Workspace,
    proposal: Proposal,
) -> None:
    """Drop Tasks that work on a project an open Flow run owns.

    Local eval 2026-11-03: while the article Flow was editing, the review saw
    its draft in the project folder and proposed its own edit Task, which saved
    a second Word file there and asked the owner to approve that one too. The
    run's later steps and its approval own those files; a Task naming the
    project or its folder is the same work twice. Its dependents go with it.
    """
    if not proposal.tasks:
        return
    from packages.core.services.workflow_project_service import open_run_project_marks

    owners = await open_run_project_marks(db, entity_id=workspace.entity_id, workspace_id=workspace.id)
    if not owners:
        return
    dropped: dict[int, str] = {}
    dropped_keys: set[str] = set()
    for task in proposal.tasks:
        text = " ".join(filter(None, (task.title, task.description, task.rationale)))
        run_id = next((run for mark, run in owners.items() if mark in text), None)
        if run_id:
            dropped[id(task)] = run_id
            if task.task_key:
                dropped_keys.add(task.task_key)
    while True:
        dependents = [task for task in proposal.tasks if id(task) not in dropped
                      and set(task.depends_on_task_keys or ()) & dropped_keys]
        if not dependents:
            break
        for task in dependents:
            dropped[id(task)] = ""
            if task.task_key:
                dropped_keys.add(task.task_key)
    if not dropped:
        return
    titles = [task.title for task in proposal.tasks if id(task) in dropped]
    proposal.tasks = [task for task in proposal.tasks if id(task) not in dropped]
    runs = sorted({run for run in dropped.values() if run})
    logger.info("Strategist: dropped %d task(s) on projects open runs own: %s", len(titles), runs)
    proposal.notes = _append_note(
        proposal.notes,
        "Left to the Flow run already working on it (" + ", ".join(runs) + "), so no separate Task was "
        "proposed for: " + "; ".join(titles[:3]) + ".",
    )


def _enforce_proposal_shape(proposal: Proposal, ctx) -> None:
    """Apply ``recipe.strategist.proposal_shape`` constraints to a fresh
    proposal cohort.

    Four things are enforced post-LLM:
      * ``max_tasks_per_cycle`` — hard cap. Excess tasks are dropped from
        the END of the list (the LLM is asked to put highest-impact first,
        so trimming the tail is the least bad option). A note is appended.
      * ``preferred_categories`` — soft signal. Tasks whose category fields
        are outside the preferred set are kept but flagged in the note.
      * ``must_include_categories_per_week`` — soft signal. If the cohort
        contains zero tasks in a "must include" category, a note prompts
        the operator (we don't fabricate tasks).
      * ``task_contracts`` — machine-readable ownership constraints for named
        task keys. Only explicitly configured fields are replaced.

    Hard rejection (drop) is reserved for the max cap because it's the
    only constraint with a clear, non-arbitrary truncation rule.
    """
    shape = (getattr(ctx, "strategist_template", None) or {}).get("proposal_shape")
    if not isinstance(shape, dict) or not shape:
        return

    max_cap = shape.get("max_tasks_per_cycle")
    if isinstance(max_cap, int) and max_cap >= 0 and len(proposal.tasks) > max_cap:
        dropped = len(proposal.tasks) - max_cap
        kept = list(proposal.tasks[:max_cap])
        # Rewrite depends_on_task_keys against the surviving set.
        kept_keys = {t.task_key for t in kept if t.task_key}
        for t in kept:
            t.depends_on_task_keys = [
                k for k in t.depends_on_task_keys if k in kept_keys
            ]
        proposal.tasks = kept
        proposal.notes = _append_note(
            proposal.notes,
            f"Dropped {dropped} proposal(s) above proposal_shape.max_tasks_per_cycle={max_cap}.",
        )

    task_contracts = shape.get("task_contracts")
    if isinstance(task_contracts, dict):
        for task in proposal.tasks:
            task_key = str(getattr(task, "task_key", "") or "").strip()
            contract = task_contracts.get(task_key)
            if not task_key or not isinstance(contract, dict):
                continue

            owner_service_key = contract.get("owner_service_key")
            if isinstance(owner_service_key, str) and owner_service_key.strip():
                task.owner_service_key = owner_service_key.strip()

            if "delegate_service_keys" in contract:
                delegate_service_keys = contract.get("delegate_service_keys")
                if isinstance(delegate_service_keys, list):
                    task.delegate_service_keys = [
                        str(service_key).strip()
                        for service_key in delegate_service_keys
                        if str(service_key or "").strip()
                    ]

    preferred = [str(c) for c in (shape.get("preferred_categories") or []) if c]
    if preferred and proposal.tasks:
        prefset = set(preferred)
        outside = [
            (t.title, _task_category(t))
            for t in proposal.tasks
            if _task_category(t) and _task_category(t) not in prefset
        ]
        if outside:
            sample = "; ".join(f"{title!r} ({cat})" for title, cat in outside[:3])
            proposal.notes = _append_note(
                proposal.notes,
                f"Some proposals fall outside preferred_categories "
                f"{sorted(prefset)}: {sample}. "
                "Consider whether they're worth approving.",
            )

    must_weekly = [
        str(c) for c in (shape.get("must_include_categories_per_week") or []) if c
    ]
    if must_weekly and proposal.tasks:
        present = {_task_category(t) for t in proposal.tasks}
        missing = [c for c in must_weekly if c not in present]
        if missing:
            proposal.notes = _append_note(
                proposal.notes,
                f"This cohort doesn't include any task in must-include "
                f"category/categories: {missing}. The Strategist may schedule "
                f"one in a future cycle.",
            )


def _task_category(task) -> str | None:
    """Best-effort task category lookup — Proposal schema doesn't have a
    formal category field today, so we look in details first, then fall
    back to a 'kind' field if the LLM produced one."""
    details = getattr(task, "details", None) or {}
    if isinstance(details, dict):
        for k in ("category", "task_category", "kind"):
            v = details.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    kind = getattr(task, "kind", None)
    if isinstance(kind, str) and kind.strip():
        return kind.strip()
    return None


# ── Skip-condition evaluator ──────────────────────────────────────────

_SKIP_COND_RE = re.compile(
    r"^\s*(?P<name>[a-z_]+)\s*"
    r"(?P<op>==|!=|<=|>=|<|>)\s*"
    r"(?P<value>-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


def _evaluate_skip_conditions(ctx) -> str | None:
    """Evaluate ``recipe.strategist.cadence.trigger_conditions.skip_if_any``.

    Returns the matched expression string if any condition fires (caller
    skips the review); ``None`` if no expression matched OR no conditions
    are configured.

    Supported grammar — intentionally tiny so the template can be authored
    by hand without a Python sandbox risk:

      ``<name> <op> <value>``   where op in <, <=, >, >=, ==, !=
      ``<name>``                bare name → truthy check on the resolved value

    Recognised names:
      ``open_proposed_tasks_count``   len of open_proposed_tasks
      ``recent_proposal_count``       sum of recent_proposal_outcomes
      ``missing_setup_count``         len of missing_setup
      ``calibration_sample_size``     ctx.calibration.get("sample_size", 0)
      ``budget_remaining_pct``        workspace.monthly_budget_usd → spent
      ``goals_count``                 len of goals

    Unknown names raise nothing (logged as warning + treated as 0) so an
    author mistyping a name doesn't accidentally skip every review.
    """
    tpl = getattr(ctx, "strategist_template", None) or {}
    cadence = tpl.get("cadence")
    if not isinstance(cadence, dict):
        return None
    triggers = cadence.get("trigger_conditions")
    if not isinstance(triggers, dict):
        return None
    skip_if_any = triggers.get("skip_if_any") or []
    if not isinstance(skip_if_any, list):
        return None

    for expr in skip_if_any:
        if not isinstance(expr, str):
            continue
        if _eval_one_condition(expr.strip(), ctx):
            return expr

    return None


def _eval_one_condition(expr: str, ctx) -> bool:
    if not expr:
        return False
    m = _SKIP_COND_RE.match(expr)
    if m is None:
        # Bare-name form: truthy if the value is non-zero / non-empty.
        try:
            v = _resolve_skip_name(expr.strip(), ctx)
            return bool(v)
        except KeyError:
            logger.warning("Strategist: unknown skip_if name %r", expr)
            return False
    name = m.group("name")
    op = m.group("op")
    try:
        rhs = float(m.group("value"))
    except ValueError:
        return False
    try:
        lhs_raw = _resolve_skip_name(name, ctx)
    except KeyError:
        logger.warning("Strategist: unknown skip_if name %r in expr %r", name, expr)
        return False
    try:
        lhs = float(lhs_raw if lhs_raw is not None else 0)
    except (TypeError, ValueError):
        return False
    return {
        "==": lhs == rhs,
        "!=": lhs != rhs,
        "<": lhs < rhs,
        "<=": lhs <= rhs,
        ">": lhs > rhs,
        ">=": lhs >= rhs,
    }.get(op, False)


def _resolve_skip_name(name: str, ctx) -> float | int:
    """Return the numeric value for a known skip-condition variable.
    Raises KeyError for unknown names so callers can log + treat as 0."""
    name = name.lower()
    if name == "open_proposed_tasks_count":
        return len(getattr(ctx, "open_proposed_tasks", []) or [])
    if name == "recent_proposal_count":
        outcomes = getattr(ctx, "recent_proposal_outcomes", {}) or {}
        return sum(len(v or []) for v in outcomes.values())
    if name == "missing_setup_count":
        return len(getattr(ctx, "missing_setup", []) or [])
    if name == "calibration_sample_size":
        cal = getattr(ctx, "calibration", {}) or {}
        return int(cal.get("sample_size", 0) or 0)
    if name == "goals_count":
        return len(getattr(ctx, "goals", []) or [])
    if name == "budget_remaining_pct":
        ws = getattr(ctx, "workspace", None)
        if ws is None:
            return 100
        cap = getattr(ws, "monthly_budget_usd", None)
        spent = getattr(ws, "monthly_spent_usd", None)
        if cap in (None, 0):
            return 100
        try:
            return max(0.0, min(100.0, (1.0 - float(spent or 0) / float(cap)) * 100.0))
        except (TypeError, ValueError, ZeroDivisionError):
            return 100
    raise KeyError(name)


# ── suppression bookkeeping ───────────────────────────────────────────

_CONFLICT_SAMPLE_LIMIT = 10

async def _stale_cohort_action(db: AsyncSession, workspace: Workspace, ctx) -> bool:
    """For an autonomous review over an undecided cohort; True = run in revise mode.

    Past the unanswered-authorization window (the same one that expires its
    card) the cohort is closed as EXPIRED and the review runs normally. Past
    STALE_COHORT_REVISE_AFTER the review runs, at most once per window, and
    may replace the cohort. Younger cohorts keep blocking (False).
    """
    from packages.core.services.hitl_reminders import UNANSWERED_AUTHORIZATION_HOURS

    opened_at = open_cohort_opened_at(ctx.open_proposed_tasks, ctx.open_proposed_items)
    if opened_at is None:
        return False
    now = datetime.now(timezone.utc)
    if now - opened_at >= timedelta(hours=UNANSWERED_AUTHORIZATION_HOURS):
        await close_open_proposals(
            db,
            entity_id=workspace.entity_id,
            open_tasks=ctx.open_proposed_tasks,
            open_items=ctx.open_proposed_items,
            reason=EXPIRE_REASON,
            reason_code=EXPIRE_REASON_CODE,
            actor_kind="system",
        )
        await db.commit()
        ctx.open_proposed_tasks = []
        ctx.open_proposed_items = []
        return False
    if now - opened_at < STALE_COHORT_REVISE_AFTER:
        return False
    settings = dict(workspace.settings or {})
    strategist_settings = dict(settings.get(_STRATEGIST_SETTINGS_KEY) or {})
    last = strategist_settings.get("stale_cohort_revised_at")
    try:
        last_at = datetime.fromisoformat(last) if isinstance(last, str) else None
    except ValueError:
        last_at = None
    if last_at is not None and now - last_at < STALE_COHORT_REVISE_AFTER:
        return False
    # Recorded before the model call, so an empty result still counts and a
    # stale cohort costs at most one review per window.
    strategist_settings["stale_cohort_revised_at"] = now.isoformat()
    settings[_STRATEGIST_SETTINGS_KEY] = strategist_settings
    workspace.settings = settings
    await db.commit()
    return True


def open_proposal_conflict(
    open_tasks: list[Task],
    *,
    open_items: list[dict] | None = None,
) -> dict:
    """Describe the undecided cohort that blocks a review.

    The shape is the contract the chat tool hands to the model when a
    human-requested review cannot run: how many proposals, what they are
    called, which review produced them, and when.
    """
    normalized = [
        {
            "id": task.id,
            "task_id": task.id,
            "item_id": None,
            "title": task.title,
            "review_id": (task.details or {}).get("strategist_review_id")
            if isinstance(task.details, dict)
            else None,
            "created_at": task.created_at,
        }
        for task in open_tasks
    ]
    normalized.extend({
        "id": str(item.get("id") or ""),
        "task_id": None,
        "item_id": str(item.get("id") or "") or None,
        "title": str(item.get("title") or item.get("kind") or "Proposal"),
        "review_id": item.get("review_id"),
        "created_at": item.get("created_at"),
    } for item in (open_items or []))
    ordered = sorted(
        normalized,
        key=lambda item: (item.get("created_at") or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )
    proposals: list[dict] = []
    review_ids: list[str] = []
    for item in ordered[:_CONFLICT_SAMPLE_LIMIT]:
        review_id = item.get("review_id")
        if review_id and review_id not in review_ids:
            review_ids.append(str(review_id))
        proposals.append({
            "task_id": item.get("task_id"),
            "item_id": item.get("item_id"),
            "title": item.get("title"),
            "review_id": review_id,
            "proposed_at": item["created_at"].isoformat() if item.get("created_at") else None,
        })
    newest = ordered[0].get("created_at") if ordered else None
    oldest = ordered[-1].get("created_at") if ordered else None
    task_ids = sorted(task.id for task in open_tasks)
    item_ids = sorted(
        str(item.get("id") or "")
        for item in (open_items or [])
        if str(item.get("id") or "")
    )
    fingerprint_ids = [f"task:{task_id}" for task_id in task_ids]
    fingerprint_ids.extend(f"item:{item_id}" for item_id in item_ids)
    return {
        "kind": "open_proposals",
        "open_count": len(normalized),
        "review_ids": review_ids,
        "review_id": review_ids[0] if review_ids else None,
        "proposals": proposals,
        "newest_proposed_at": newest.isoformat() if newest else None,
        "oldest_proposed_at": oldest.isoformat() if oldest else None,
        "task_ids": task_ids,
        "item_ids": item_ids,
        "fingerprint": _fingerprint("open_proposals", sorted(fingerprint_ids)),
    }


def _fingerprint(kind: str, parts: list[str]) -> str:
    digest = hashlib.sha1(
        "|".join(parts).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()[:16]
    return f"{kind}:{digest}"


CHAT_TURN_WAIT = timedelta(minutes=3)
_CHAT_TURN_POLL_SECONDS = 5
#: A chat turn older than this is stuck, not answering anyone.
_CHAT_TURN_FRESH = timedelta(minutes=15)


async def _wait_for_chat_turns(db: AsyncSession, workspace_id: str) -> None:
    """Let a chat turn in progress finish before a review reads the Workspace.

    A review that starts mid-turn sees what someone just asked but not what
    the chat already did about it, and proposes the same work again.
    """
    from packages.core.models.runtime_run import RuntimeRun, RuntimeRunStatus

    deadline = datetime.now(timezone.utc) + CHAT_TURN_WAIT
    while True:
        now = datetime.now(timezone.utc)
        running = (await db.execute(
            select(RuntimeRun.id).where(
                RuntimeRun.workspace_id == workspace_id,
                RuntimeRun.conversation_id.is_not(None),
                RuntimeRun.parent_run_id.is_(None),
                RuntimeRun.status.in_(RuntimeRunStatus.active_root()),
                RuntimeRun.created_at >= now - _CHAT_TURN_FRESH,
            ).limit(1)
        )).scalar_one_or_none()
        # End the read so waiting holds no transaction.
        await db.commit()
        if running is None or now >= deadline:
            return
        await asyncio.sleep(_CHAT_TURN_POLL_SECONDS)


async def _active_work_batch_with_open_tasks(
    db: AsyncSession,
    workspace: Workspace,
) -> dict | None:
    from packages.core.models.workspace import WorkspaceWorkBatch
    from packages.core.services.task_state_machine import TERMINAL_STATUSES

    batches = list((await db.execute(
        select(WorkspaceWorkBatch)
        .where(
            WorkspaceWorkBatch.workspace_id == workspace.id,
            WorkspaceWorkBatch.entity_id == workspace.entity_id,
            WorkspaceWorkBatch.status == "active",
        )
        .order_by(WorkspaceWorkBatch.created_at.asc())
    )).scalars().all())
    for batch in batches:
        task_ids = [str(task_id) for task_id in (batch.task_ids or []) if str(task_id).strip()]
        if not task_ids:
            continue
        rows = list((await db.execute(
            select(Task.id, Task.status).where(
                Task.workspace_id == workspace.id,
                Task.entity_id == workspace.entity_id,
                Task.id.in_(task_ids),
            )
        )).all())
        statuses = {task_id: status for task_id, status in rows}
        open_task_ids = [
            task_id
            for task_id in task_ids
            if statuses.get(task_id) not in TERMINAL_STATUSES
        ]
        if open_task_ids:
            return {
                "batch_id": batch.id,
                "open_task_ids": open_task_ids,
                "source_kind": batch.source_kind,
            }
    return None


async def _refresh_internal_goal_measurements_for_review(
    db: AsyncSession,
    workspace: Workspace,
) -> dict[str, object]:
    """Measure workspace-internal goals before the Strategist reads context.

    External KPIs still come from their configured integrations/cadence. The
    internal provider is different: it is derived from Manor runtime evidence
    (linked tasks, task status, actual/estimated impact), so a review should
    refresh it synchronously before deciding whether to propose more work.
    """
    from packages.core.goals.measurement import MeasurementError, measure_goal
    from packages.core.goals.scheduling import is_workspace_internal_measurement_source

    goals = list((await db.execute(
        select(Goal).where(
            Goal.workspace_id == workspace.id,
            Goal.entity_id == workspace.entity_id,
            Goal.status == GoalStatus.ACTIVE.value,
        )
    )).scalars().all())

    measured = 0
    skipped = 0
    errors: list[dict[str, str]] = []
    for goal in goals:
        if not is_workspace_internal_measurement_source(goal.measurement_source):
            continue
        try:
            result = await measure_goal(
                goal.id,
                db=db,
                require_autonomous_runtime=False,
            )
            if result.get("skipped"):
                skipped += 1
            else:
                measured += 1
        except MeasurementError as exc:
            errors.append({"goal_id": goal.id, "error": str(exc)})
            logger.info("Strategist: internal goal measurement skipped for %s: %s", goal.id, exc)
        except Exception as exc:
            errors.append({"goal_id": goal.id, "error": str(exc)})
            logger.exception("Strategist: failed to refresh internal goal %s", goal.id)

    return {"measured": measured, "skipped": skipped, "errors": errors}


async def _create_proposal_work_batch(
    db: AsyncSession,
    tasks: list[Task],
    *,
    review_id: str,
) -> str | None:
    first = tasks[0] if tasks else None
    if first is None or not first.workspace_id:
        return None
    from packages.core.services.workspace_operation_service import create_work_batch

    batch = await create_work_batch(
        db,
        workspace_id=first.workspace_id,
        entity_id=first.entity_id,
        task_ids=[task.id for task in tasks],
        source_kind="strategist_proposal",
        summary=f"Strategist proposal task wave ({len(tasks)} tasks)",
        details={"strategist_review_id": review_id},
    )
    try:
        from packages.core.services.workspace_service import record_activity

        await record_activity(
            db,
            first.workspace_id,
            first.entity_id,
            event_type="workspace_work_batch.started",
            summary=f"Strategist task wave started: {len(tasks)} task(s)",
            details={
                "batch_id": batch.id,
                "review_id": review_id,
                "task_ids": [task.id for task in tasks],
                "source_kind": "strategist_proposal",
            },
        )
    except Exception:
        logger.debug("Strategist: failed to record work batch start activity", exc_info=True)
    return batch.id


async def _record_proposal_approval_activity(
    db: AsyncSession,
    *,
    tasks: list[Task],
    review_id: str,
    task_ids: list[str],
    batch_id: str | None,
) -> None:
    first = next((task for task in tasks if task.workspace_id), None)
    if first is None or not first.workspace_id:
        return
    try:
        from packages.core.services.workspace_service import record_activity

        await record_activity(
            db,
            first.workspace_id,
            first.entity_id,
            event_type="strategist_proposal.approved",
            summary=f"Strategist proposal approved: {len(task_ids)} task(s)",
            details={
                "review_id": review_id,
                "batch_id": batch_id,
                "task_ids": list(task_ids),
            },
        )
    except Exception:
        logger.debug("Strategist: failed to record proposal approval activity", exc_info=True)


_UNSUPPORTED_AUTO_APPROVAL_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\balign(?:s)?\s+with\s+the\s+auto[- ]approved\s+action\s+types\s+per\s+governance\s+policy\b",
            re.IGNORECASE,
        ),
        "stays within low-risk internal work that does not require HITL",
    ),
    (
        re.compile(
            r"\bauto[- ]approved(?:\s+per\s+governance\s+policy)?\b",
            re.IGNORECASE,
        ),
        "low-risk internal work",
    ),
    (
        re.compile(
            r"\bautomatically\s+approved(?:\s+per\s+governance\s+policy)?\b",
            re.IGNORECASE,
        ),
        "low-risk internal work",
    ),
    (
        re.compile(r"\bauto[- ]approve(?:d)?\s+actions?\b", re.IGNORECASE),
        "low-risk internal actions",
    ),
)


def _sanitize_governance_language(proposal: Proposal, ctx) -> None:
    """Avoid surfacing unsupported auto-approval claims to the operator.

    The LLM sometimes treats "internal/read-only/draft-only" as equivalent to
    platform auto-approval. Governance distinguishes those: low-risk work may
    be safe to propose, but it is not auto-approved unless a policy pattern
    explicitly says so.
    """
    policy = getattr(ctx, "governance_policy", None) or {}
    approval = policy.get("approval") or {}
    override = approval.get("policy", approval)
    if override.get("mode") == "automatic" or any(rule.get("effect") == "allow" for rule in override.get("rules", [])):
        return

    proposal.summary = _sanitize_unsupported_auto_approval_text(proposal.summary)
    if proposal.notes:
        proposal.notes = _sanitize_unsupported_auto_approval_text(proposal.notes)
    for task in proposal.tasks:
        if task.description:
            task.description = _sanitize_unsupported_auto_approval_text(task.description)
        if task.rationale:
            task.rationale = _sanitize_unsupported_auto_approval_text(task.rationale)
        if task.estimated_impact and task.estimated_impact.rationale:
            task.estimated_impact.rationale = _sanitize_unsupported_auto_approval_text(
                task.estimated_impact.rationale,
            )


def _sanitize_unsupported_auto_approval_text(text: str) -> str:
    cleaned = text
    for pattern, replacement in _UNSUPPORTED_AUTO_APPROVAL_REPLACEMENTS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _task_expected_output_from_proposed(pt: ProposedTask) -> dict:
    """Build the Task.expected_output payload from a ProposedTask's deliverables."""

    payload = dict(pt.expected_output or {})
    payload["deliverables"] = [d.model_dump() for d in pt.deliverables]
    return payload


async def _persist_tasks(
    db: AsyncSession,
    workspace: Workspace,
    proposal: Proposal,
    *,
    automation_origin: dict[str, str] | None = None,
) -> list[str]:
    ids: list[str] = []
    rows_by_key: dict[str, Task] = {}
    pending_key_deps: dict[str, list[str]] = {}
    pending_goal_links: list[tuple[Task, str, float | None]] = []

    used_keys: dict[str, int] = {}
    requested_goal_ids = {
        str(pt.estimated_impact.goal_id)
        for pt in proposal.tasks
        if pt.estimated_impact and pt.estimated_impact.goal_id
    }
    valid_goal_ids: set[str] = set()
    if requested_goal_ids:
        valid_goal_ids = set((await db.execute(
            select(Goal.id).where(
                Goal.entity_id == workspace.entity_id,
                Goal.workspace_id == workspace.id,
                Goal.id.in_(requested_goal_ids),
            )
        )).scalars().all())

    for pt in proposal.tasks:
        if pt.required_skills:
            await _validate_owner_required_skills(db, workspace, pt)

    for pt in proposal.tasks:
        base_key = _proposal_task_key(pt.task_key or pt.title)
        count = used_keys.get(base_key, 0)
        used_keys[base_key] = count + 1
        task_key = base_key if count == 0 else f"{base_key}_{count + 1}"
        owner_sub_id = await _resolve_subscription_id(
            db, workspace.id, workspace.entity_id, pt.owner_service_key,
        )
        depends_on_keys = [_proposal_task_key(k) for k in (pt.depends_on_task_keys or [])]
        details = {
            "strategist_review_id": proposal.review_id,
            "strategist_task_key": task_key,
            "depends_on_task_keys": depends_on_keys,
            "estimated_impact": pt.estimated_impact.model_dump() if pt.estimated_impact else None,
            "rationale": pt.rationale,
        }
        if automation_origin is not None:
            details["automation_origin"] = dict(automation_origin)
        if pt.external_action is not None:
            details["external_action"] = pt.external_action.model_dump(mode="json")
        runtime_context = merge_task_runtime_capabilities(
            {},
            pt.required_capabilities,
            replace=True,
        )
        if runtime_context:
            details["runtime_context"] = runtime_context
        row = Task(
            id=generate_ulid(),
            entity_id=workspace.entity_id,
            workspace_id=workspace.id,
            title=pt.title,
            description=pt.description,
            status="proposed",
            priority=pt.priority,
            task_type="ai_generated",
            details=details,
            owner_service_key=pt.owner_service_key,
            owner_subscription_id=owner_sub_id,
            delegate_service_keys=list(pt.delegate_service_keys),
            required_skills=list(pt.required_skills),
            expected_output=_task_expected_output_from_proposed(pt),
            creator_id=None,
        )
        from packages.core.ai.runtime.task_requirements import (
            apply_workspace_service_task_requirements,
        )

        apply_workspace_service_task_requirements(row, workspace)
        db.add(row)
        ids.append(row.id)
        rows_by_key[task_key] = row
        pending_key_deps[task_key] = depends_on_keys
        if (
            pt.estimated_impact
            and pt.estimated_impact.goal_id
            and pt.estimated_impact.goal_id in valid_goal_ids
        ):
            pending_goal_links.append((
                row,
                pt.estimated_impact.goal_id,
                pt.estimated_impact.metric_delta,
            ))
    await db.flush()

    if pending_goal_links:
        from packages.core.goals.service import link_task_to_goal

        for row, goal_id, metric_delta in pending_goal_links:
            await link_task_to_goal(
                db,
                goal_id=goal_id,
                task_id=row.id,
                contribution="direct",
                estimated_impact=metric_delta,
            )

    for task_key, row in rows_by_key.items():
        dep_ids = [
            rows_by_key[dep_key].id
            for dep_key in pending_key_deps.get(task_key, [])
            if dep_key in rows_by_key and rows_by_key[dep_key].id != row.id
        ]
        if dep_ids:
            details = dict(row.details or {})
            details["depends_on_task_ids"] = dep_ids
            row.details = details
    await db.flush()
    return ids


def _proposal_task_key(value: str | None) -> str:
    """Normalize LLM-provided task keys into compact stable ids."""
    base = re.sub(r"[^a-zA-Z0-9_]+", "_", str(value or "task").strip().lower())
    base = re.sub(r"_+", "_", base).strip("_") or "task"
    return base[:80]


async def _record_strategist_review_evidence(
    db: AsyncSession,
    *,
    workspace: Workspace,
    proposal: Proposal,
    trigger: ReviewTrigger,
    task_ids: list[str],
    ctx,
) -> None:
    """Record the Strategist's own decision so later loops can inspect it."""
    try:
        from packages.core.services.runtime_learning import record_runtime_evidence
        from packages.core.services.workspace_evaluation import record_workspace_evaluation_snapshot

        evaluation_evidence_id = None
        workspace_evaluation = getattr(ctx, "workspace_evaluation", None)
        if isinstance(workspace_evaluation, dict):
            evaluation_evidence = await record_workspace_evaluation_snapshot(
                db,
                workspace_evaluation,
                entity_id=workspace.entity_id,
                workspace_id=workspace.id,
                source="strategist",
                trace_id=proposal.review_id,
            )
            evaluation_evidence_id = evaluation_evidence.id

        task_summaries = []
        for task in proposal.tasks:
            impact = task.estimated_impact.model_dump() if task.estimated_impact else None
            task_summaries.append({
                "task_key": task.task_key,
                "title": task.title,
                "owner_service_key": task.owner_service_key,
                "delegate_service_keys": list(task.delegate_service_keys or []),
                "depends_on_task_keys": list(task.depends_on_task_keys or []),
                "required_capabilities": list(task.required_capabilities or []),
                "priority": task.priority,
                "estimated_impact": impact,
                "rationale": task.rationale,
            })

        await record_runtime_evidence(
            db,
            entity_id=workspace.entity_id,
            workspace_id=workspace.id,
            trace_id=proposal.review_id,
            evidence_type="strategist_review",
            source="strategist",
            status="succeeded",
            summary=f"Strategist proposed {len(task_ids)} task(s): {proposal.summary[:500]}",
            details={
                "review_id": proposal.review_id,
                "trigger_kind": trigger.kind.value,
                "trigger_detail": trigger.detail,
                "proposal_summary": proposal.summary,
                "notes": proposal.notes,
                "task_ids": list(task_ids),
                "tasks": task_summaries,
                "input_snapshot": {
                    "goal_count": len(getattr(ctx, "goals", []) or []),
                    "recent_task_count": len(getattr(ctx, "recent_tasks", []) or []),
                    "recent_plan_count": len(getattr(ctx, "recent_plans", []) or []),
                    "runtime_evidence_count": len(getattr(ctx, "recent_runtime_evidence", []) or []),
                    "learning_candidate_count": len(getattr(ctx, "learning_candidates", []) or []),
                    "work_batch_reconciliation": list(getattr(ctx, "work_batch_reconciliation", []) or [])[:10],
                    "open_proposed_count": len(getattr(ctx, "open_proposed_tasks", []) or []),
                    "missing_setup": list(getattr(ctx, "missing_setup", []) or []),
                    "configured_integrations": list(getattr(ctx, "configured_integrations", []) or [])[:30],
                    "configured_channels": list(getattr(ctx, "configured_channels", []) or [])[:20],
                    "knowledge_net_count": len(getattr(ctx, "knowledge_nets", []) or []),
                    "governance_approval": (getattr(ctx, "governance_policy", None) or {}).get("approval"),
                    "workspace_evaluation_score": (
                        (workspace_evaluation.get("overall") or {}).get("score")
                        if isinstance(workspace_evaluation, dict) else None
                    ),
                    "workspace_evaluation_evidence_id": evaluation_evidence_id,
                },
            },
            metrics={
                "task_count": len(proposal.tasks),
                "persisted_task_count": len(task_ids),
                "notes_present": bool(proposal.notes),
            },
        )
    except Exception:
        logger.warning("Failed to record strategist runtime evidence", exc_info=True)


async def _resolve_subscription_id(
    db: AsyncSession, workspace_id: str, entity_id: str, service_key: str,
) -> Optional[str]:
    """Find the active AgentSubscription for a service_key in this workspace."""
    from packages.core.models.workspace import AgentSubscription
    result = await db.execute(
        select(AgentSubscription.id).where(
            AgentSubscription.workspace_id == workspace_id,
            AgentSubscription.entity_id == entity_id,
            AgentSubscription.service_key == service_key,
            AgentSubscription.status == "active",
        ).limit(1)
    )
    row = result.scalar_one_or_none()
    return row


async def _validate_owner_required_skills(
    db: AsyncSession, workspace: Workspace, task: ProposedTask,
) -> None:
    from packages.core.models.skill import AgentSkillBinding, Skill
    from packages.core.models.workspace import AgentSubscription

    agent_ids = select(AgentSubscription.agent_id).where(
        AgentSubscription.workspace_id == workspace.id,
        AgentSubscription.entity_id == workspace.entity_id,
        AgentSubscription.service_key == task.owner_service_key,
        AgentSubscription.status == "active",
    )
    bound_ids = select(AgentSkillBinding.skill_id).where(
        AgentSkillBinding.agent_id.in_(agent_ids),
        AgentSkillBinding.status == "active",
    )
    available = set((await db.execute(
        select(Skill.slug).where(
            Skill.slug.in_(task.required_skills),
            Skill.status == "active",
            or_(Skill.entity_id == workspace.entity_id, Skill.entity_id.is_(None)),
            or_(Skill.workspace_id.is_(None), Skill.workspace_id == workspace.id),
            or_(Skill.is_public.is_(True), Skill.id.in_(bound_ids)),
        )
    )).scalars().all())
    missing = set(task.required_skills) - available
    if missing:
        raise StrategistError(
            f"Task {task.title!r} requires unavailable owner Skills: {sorted(missing)}"
        )


# ── Non-task item digests for the cohort card ─────────────────────────

# target_kind → the noun an operator recognises.
_TARGET_NOUN: dict[str, str] = {
    "scheduled_job": "automation",
    "workflow_binding": "workflow binding",
    "workflow_definition": "workflow",
    "goal": "goal",
}

# operation → the verb that opens the one-line summary.
_OPERATION_VERB: dict[str, str] = {
    "create": "Create",
    "update": "Update",
    "pause": "Pause",
    "resume": "Resume",
    "delete": "Delete",
    "archive": "Archive",
    "update_deadline": "Change deadline of",
}

# Non-task kinds that wait on the cohort card. human_request items never
# do — they open a HumanCommitment answered from the Human queue.
_CARD_ITEM_KINDS: tuple[ProposalItemKind, ...] = (
    ProposalItemKind.AUTOMATION_CHANGE,
    ProposalItemKind.WORKFLOW_CHANGE,
    ProposalItemKind.GOAL_CHANGE,
    ProposalItemKind.EXPERIMENT,
    ProposalItemKind.WORKFLOW_RUN,
)


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def _pending_item_digests(db: AsyncSession, *, review_id: str) -> list[dict]:
    """Compact renderings of the non-task items still awaiting a human
    decision, for the proposal card's ``pending_action``.

    Shape per item: ``{item_id, kind, action_key, risk_level, summary}``.
    ``summary`` is deterministic (operation + target name), never a second
    LLM call — the card must render identically on every replay.
    """
    from packages.core.models.proposal import ProposalItemRecord, ProposalRecord

    items = list((await db.execute(
        select(ProposalItemRecord)
        .join(ProposalRecord, ProposalItemRecord.proposal_id == ProposalRecord.id)
        .where(
            ProposalRecord.review_id == review_id,
            ProposalItemRecord.status == ProposalItemStatus.PROPOSED,
            ProposalItemRecord.kind.in_(_CARD_ITEM_KINDS),
        )
        .order_by(ProposalItemRecord.created_at.asc(), ProposalItemRecord.id.asc())
    )).scalars().all())
    return [
        {
            "item_id": item.id,
            "kind": item.kind,
            "action_key": item.action_key,
            "risk_level": item.risk_level,
            "summary": await _proposal_item_summary(db, item),
        }
        for item in items
    ]


async def _proposal_item_summary(db: AsyncSession, item) -> str:
    """One human-readable line for a non-task proposal item."""
    payload = item.payload if isinstance(item.payload, dict) else {}
    if item.kind == ProposalItemKind.EXPERIMENT:
        text = str(payload.get("hypothesis") or "").strip()
        return _clip(text or str(payload.get("experiment_key") or "experiment"), 140)
    if item.kind == ProposalItemKind.WORKFLOW_RUN:
        ref = payload.get("workflow_ref") if isinstance(payload.get("workflow_ref"), dict) else {}
        title = str(ref.get("workflow_slug") or payload.get("run_key") or "Flow")
        return _clip(f"Run {title}", 140)

    operation = str(payload.get("operation") or "").strip()
    target_kind = str(payload.get("target_kind") or "").strip()
    noun = _TARGET_NOUN.get(target_kind) or (target_kind.replace("_", " ") or "target")
    name = await _change_target_name(db, target_kind, payload)
    quoted = f' "{_clip(name, 60)}"' if name else ""

    if operation == "update_target":
        direction = await _goal_target_direction(db, payload)
        return f"{direction} target of{quoted or ' the goal'}"
    if operation == "update":
        patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
        fields = ", ".join(sorted(str(key) for key in patch)[:3])
        suffix = f" ({fields})" if fields else ""
        return f"Update {noun}{quoted}{suffix}"
    verb = _OPERATION_VERB.get(operation) or (
        operation.replace("_", " ").capitalize() if operation else "Change"
    )
    return f"{verb} {noun}{quoted}".strip()


async def _change_target_name(
    db: AsyncSession, target_kind: str, payload: dict,
) -> Optional[str]:
    """Display name of a change item's target — one PK lookup, no joins.

    ``create`` items have no target yet, so the proposed name/title in the
    patch stands in for it.
    """
    from packages.core.proposals.change_executor import MODEL_BY_TARGET_KIND

    patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
    target_id = payload.get("target_id")
    if not target_id:
        return str(patch.get("name") or patch.get("title") or "").strip() or None
    model = MODEL_BY_TARGET_KIND.get(target_kind)
    if model is None:
        return None
    row = await db.get(model, str(target_id))
    if row is None:
        return None
    label = getattr(row, "name", None) or getattr(row, "title", None)
    return str(label).strip() if label else None


async def _goal_target_direction(db: AsyncSession, payload: dict) -> str:
    """"Raise" / "Lower" / "Change" — read off the patch vs the live goal."""
    from decimal import Decimal, InvalidOperation

    from packages.core.models.goal import Goal

    patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
    proposed = patch.get("target_value")
    target_id = payload.get("target_id")
    if proposed is None or not target_id:
        return "Change"
    goal = await db.get(Goal, str(target_id))
    current = getattr(goal, "target_value", None) if goal is not None else None
    if current is None:
        return "Change"
    try:
        if Decimal(str(proposed)) > Decimal(str(current)):
            return "Raise"
        if Decimal(str(proposed)) < Decimal(str(current)):
            return "Lower"
    except (InvalidOperation, ValueError):
        return "Change"
    return "Change"


# ── Chat surfacing ────────────────────────────────────────────────────

def _human_request_choices(entry: dict) -> dict:
    """A human request's answers as card options, the recommended one first."""
    from packages.core.services.decision_recommendation import recommendation

    options = [str(item) for item in entry.get("options") or [] if str(item).strip()]
    recommended = str(entry.get("recommended") or "").strip()
    if not recommended:
        return {"options": options} if options else {}
    if recommended not in options:
        options.insert(0, recommended)
    reason = " ".join(str(entry.get("recommendation_reason") or "").split())[:280]
    return {
        "options": options,
        "recommendation": (
            recommendation(recommended, reason=reason) if reason
            else recommendation(recommended, reason_code="most_likely")
        ),
    }


async def _post_human_request_chat(
    workspace: Workspace,
    human_requests: list[dict],
) -> None:
    """One answerable chat card per human request (M10).

    Workspace Chat already renders ``pending_action.kind=human_input`` as
    a text+file card. The Human queue remain a second surface; answering
    either one fulfills the same commitment. Best-effort, own session —
    mirrors ``_post_proposal_chat``.
    """
    try:
        from packages.core.database import async_session
        async with async_session() as db:
            for entry in human_requests:
                kind_label = str(entry.get("request_kind") or "input").replace("_", " ")
                question = str(entry.get("question") or "").strip()
                lines = [
                    f"🙋 Strategist needs a human {kind_label}: {question}",
                ]
                if entry.get("role_required"):
                    lines.append(f"Role: {entry['role_required']}")
                if entry.get("expected_by"):
                    lines.append(f"Needed by: {entry['expected_by']}")
                await chat_service.post_message(
                    db,
                    entity_id=workspace.entity_id,
                    workspace_id=workspace.id,
                    body="\n".join(lines),
                    message_kind="hitl_request",
                    author_kind="agent",
                    refs=[{
                        "type": "human_commitment",
                        "id": entry.get("commitment_id"),
                    }],
                    pending_action={
                        "kind": PendingActionKind.HUMAN_INPUT.value,
                        "hitl_type": "input",
                        "commitment_id": entry.get("commitment_id"),
                        "prompt": question,
                        # The card shows the deadline; the body above is the text-only copy.
                        **({"expected_by": entry["expected_by"]} if entry.get("expected_by") else {}),
                        **_human_request_choices(entry),
                    },
                )
            await db.commit()
    except Exception:
        logger.warning("Strategist: failed to post human request chat", exc_info=True)


# ── Proposal card payload ─────────────────────────────────────────────
#
# The card is built from typed data, not from prose. ``_post_proposal_chat``
# emits one structured entry per task (``pending_action["tasks"]`` and
# ``meta["proposal"]["tasks"]``) and renders the SAME values into the message
# body for surfaces that only ever see text (notifications, email, Slack).
# The frontend reads the structured entries; it never parses the body back.

#: Strategist priority scale (see RUNTIME_STRATEGIST_DEFAULT_PREAMBLE).
PROPOSAL_PRIORITY_WORDS = {
    5: "critical",
    4: "high",
    3: "medium",
    2: "low",
    1: "minimal",
}

#: Priorities worth calling out. 3 (medium) is the model's default, so
#: labelling it — or anything below it — adds noise without adding signal.
PROPOSAL_PROMINENT_PRIORITIES = frozenset({5, 4})


async def _proposal_impact_goals(
    entity_id: str, goal_ids: set[str],
) -> dict[str, dict]:
    """Resolve linked goals so the card can name what a metric_delta moves.

    Best-effort: an unreadable goal simply means the task's impact is
    omitted, never a half-filled payload.
    """
    if not goal_ids:
        return {}
    try:
        from packages.core.database import async_session

        async with async_session() as db:
            rows = (await db.execute(
                select(Goal.id, Goal.title, Goal.metric_key).where(
                    Goal.entity_id == entity_id,
                    Goal.id.in_(list(goal_ids)),
                )
            )).all()
        return {
            str(row.id): {"title": row.title, "metric_key": row.metric_key}
            for row in rows
        }
    except Exception:
        logger.debug("Strategist: goal lookup for proposal card failed", exc_info=True)
        return {}


async def _proposal_basis_reports(
    entity_id: str,
    workspace_id: str,
    review_id: str,
) -> list:
    """Load the review facts needed to explain a proposal in plain language.

    The task keeps its raw ``basis`` refs for auditability. The card gets a
    separate display payload resolved from the same review, so it can show an
    observation such as "3 executions failed" instead of a ledger ULID.
    """
    if not review_id:
        return []
    try:
        from packages.core.database import async_session
        from packages.core.models.consolidation_report import ConsolidationReport

        async with async_session() as db:
            return list((await db.execute(
                select(ConsolidationReport)
                .where(
                    ConsolidationReport.entity_id == entity_id,
                    ConsolidationReport.workspace_id == workspace_id,
                    ConsolidationReport.review_id == review_id,
                )
                .order_by(ConsolidationReport.created_at.asc())
            )).scalars().all())
    except Exception:
        logger.debug("Strategist: basis lookup for proposal card failed", exc_info=True)
        return []


def _proposal_basis_display(pt: ProposedTask, reports: list) -> Optional[dict]:
    """Resolve opaque task-basis refs to readable report domains and facts."""
    if not pt.basis or not reports:
        return None

    report_refs = {
        str(ref).strip() for ref in pt.basis.report_refs if str(ref).strip()
    }
    evidence_refs = {
        str(ref).strip() for ref in pt.basis.evidence_refs if str(ref).strip()
    }
    report_domains: list[str] = []
    signals: list[dict] = []
    seen_domains: set[str] = set()
    seen_signals: set[str] = set()

    for report in reports:
        domain = str(getattr(report, "domain", "") or "").strip()
        report_id = str(getattr(report, "id", "") or "").strip()
        if domain and (domain in report_refs or report_id in report_refs):
            if domain not in seen_domains and len(report_domains) < 4:
                report_domains.append(domain)
                seen_domains.add(domain)

        observations = getattr(report, "observations", None) or []
        for observation in observations:
            if not isinstance(observation, dict):
                continue
            observation_refs = {
                str(ref).strip()
                for ref in (observation.get("evidence_refs") or [])
                if str(ref).strip()
            }
            if not evidence_refs.intersection(observation_refs):
                continue
            description = str(observation.get("description") or "").strip()
            if not description or description in seen_signals or len(signals) >= 4:
                continue
            signals.append({"description": description, "domain": domain or None})
            seen_signals.add(description)
            if domain and domain not in seen_domains and len(report_domains) < 4:
                report_domains.append(domain)
                seen_domains.add(domain)

    if not report_domains and not signals:
        return None
    return {"report_domains": report_domains, "signals": signals}


def _proposal_combination_options(action: dict) -> dict:
    """The card's choices as whole combinations, one of them recommended.

    A person decides the cohort in one tap — all of it, only the first
    decision, or not now — instead of ticking rows. The resolve endpoint's
    ``approve_selected`` already takes explicit task/item picks, so "only the
    first" is that choice with its payload fixed here. The recommended
    combination is everything; its reason is the Strategist's own rationale
    for the first decision when it gave one.
    """
    from packages.core.services.decision_recommendation import recommendation

    tasks = [entry for entry in action.get("tasks") or [] if isinstance(entry, dict)]
    items = [item for item in action.get("items") or [] if isinstance(item, dict)]
    decisions = [("task", entry.get("task_id"), entry.get("title")) for entry in tasks if entry.get("task_id")]
    decisions += [("item", item.get("item_id"), item.get("summary")) for item in items if item.get("item_id")]
    rationale = next((
        " ".join(str(entry.get("rationale") or "").split())
        for entry in tasks if str(entry.get("rationale") or "").strip()
    ), "")
    if rationale:
        first_sentence = re.split(r"(?<=[.!?。！？])\s*", rationale, maxsplit=1)[0]
        rec = recommendation("approve", reason=first_sentence[:280])
    else:
        rec = recommendation("approve", reason_code="proposal_all" if len(decisions) > 1 else "approve_once")
    count = len(decisions)
    details: dict = {
        "approve": {"label": f"Do all {count}" if count > 1 else "Do it", "label_code": "proposal.all", "label_params": {"count": count}},
        "reject": {"label": "Not now", "label_code": "proposal.none"},
    }
    if count < 2:
        return {"options": ["approve", "reject"], "option_details": details, "recommendation": rec}
    kind, first_id, first_title = decisions[0]
    details["approve_selected"] = {
        "label": f"Only the first: {first_title}" if first_title else "Only the first",
        "label_code": "proposal.first", "label_params": {"title": str(first_title or "")},
        "payload": {
            "selected_task_ids": [first_id] if kind == "task" else [],
            "selected_item_ids": [first_id] if kind == "item" else [],
        },
    }
    return {"options": ["approve", "approve_selected", "reject"], "option_details": details, "recommendation": rec}


def _proposal_task_entries(
    proposal: Proposal,
    task_ids: list[str],
    goals: dict[str, dict],
    reports: Optional[list] = None,
) -> list[dict]:
    """One typed entry per proposed task, for the card to render directly.

    Impact keys (``goal_id`` / ``goal_title`` / ``metric_key`` /
    ``metric_delta``) are present together or not at all: a predicted number
    with nothing to attach it to is not showable, so it is dropped.
    """
    entries: list[dict] = []
    for pt, task_id in zip(proposal.tasks, task_ids):
        entry: dict = {
            "task_id": task_id,
            "title": pt.title,
            "priority": int(pt.priority),
        }
        if pt.rationale:
            entry["rationale"] = pt.rationale
        if pt.basis:
            entry["basis"] = pt.basis.model_dump(mode="json")
            basis_display = _proposal_basis_display(pt, reports or [])
            if basis_display:
                entry["basis_display"] = basis_display
        impact = pt.estimated_impact
        goal = goals.get(str(impact.goal_id)) if (impact and impact.goal_id) else None
        if goal and impact.metric_delta is not None:
            entry["goal_id"] = str(impact.goal_id)
            entry["goal_title"] = goal.get("title")
            entry["metric_key"] = goal.get("metric_key")
            entry["metric_delta"] = float(impact.metric_delta)
        entries.append(entry)
    return entries


def _proposal_impact_label(entry: dict) -> str:
    """Human name for what a metric_delta moves: goal title, else metric key."""
    title = (entry.get("goal_title") or "").strip()
    if title:
        return title
    metric_key = (entry.get("metric_key") or "").strip()
    return metric_key.replace("_", " ") if metric_key else ""


def _proposal_task_body_line(entry: dict) -> str:
    """The task's line in the message body — same values as the card, in words.

    Reads naturally in a notification or an email digest, where no card and
    no ``pending_action`` ever arrive.
    """
    parts: list[str] = []
    priority = entry.get("priority")
    if priority in PROPOSAL_PROMINENT_PRIORITIES:
        parts.append(f"{PROPOSAL_PRIORITY_WORDS[priority]} priority")
    if entry.get("metric_delta") is not None:
        label = _proposal_impact_label(entry)
        delta = f"{entry['metric_delta']:+g}"
        parts.append(
            f"expected {delta} toward “{label}”" if label else f"expected {delta}"
        )
    suffix = f" — {', '.join(parts)}" if parts else ""
    return f"  • {entry['title']}{suffix}"


async def _publish_proposal_chat_message(
    workspace: Workspace,
    message: Message,
) -> None:
    """Publish a committed Proposal message without weakening durability."""
    try:
        await chat_service.publish_workspace_chat_message_event(
            workspace.entity_id,
            workspace_id=workspace.id,
            message=message,
        )
    except Exception:  # noqa: BLE001 — the committed card remains authoritative
        logger.debug(
            "Strategist: proposal realtime publish failed (non-blocking)",
            exc_info=True,
        )


async def _notify_proposal_users(
    workspace: Workspace,
    proposal: Proposal,
    task_ids: list[str],
    *,
    items: list[dict],
    auto_approved: bool,
    auto_approved_action_key: str | None,
) -> None:
    """Notify entity users after the Proposal card transaction commits."""
    if not task_ids and not items:
        # A reply to a requested review has nothing for anyone else to decide.
        return
    try:
        from packages.core.database import async_session
        from packages.core.models.user import User
        from packages.core.permissions import resolve_effective_user_role_name
        from packages.core.services.notify import notify
        from packages.core.services.workspace_access import (
            user_can_read_workspace_by_identity,
        )

        auto_approve_label = (
            strategist_action_label(auto_approved_action_key)
            if auto_approved_action_key
            else None
        )
        auto_approve_reason = (
            f"Auto-approved by your standing approval for “{auto_approve_label}”. "
            "Manage this in Settings → Approval automation."
            if auto_approve_label
            else (
                "Started by an explicitly authorized automation."
            )
        )
        task_count = len(task_ids)
        count_label = (
            f"{task_count} task{'s' if task_count != 1 else ''}"
            if task_count or not items
            else f"{len(items)} change{'s' if len(items) != 1 else ''}"
        )
        raw_title = (
            f"Proposal needs review: {proposal.summary or count_label}"
            if items
            else f"Proposal auto-approved: {proposal.summary or count_label}"
            if auto_approved
            else f"New proposal: {proposal.summary or count_label}"
        )
        notif_title = raw_title[:490] + "…" if len(raw_title) > 490 else raw_title
        notif_body = (
            (
                f"{workspace.name} — {count_label} already approved and started; "
                f"{len(items)} other item{'s' if len(items) != 1 else ''} still "
                f"require{'s' if len(items) == 1 else ''} approval. Review the remaining items."
            )
            if auto_approved and items
            else f"{workspace.name} — started {count_label}. {auto_approve_reason}"
            if auto_approved
            else (
                f"{workspace.name} — Strategist proposed {count_label}. "
                "Review and approve to start execution."
            )
        )
        async with async_session() as notification_db:
            users = list((
                await notification_db.execute(
                    select(User).where(
                        User.entity_id == workspace.entity_id,
                        User.status == "active",
                    )
                )
            ).scalars().all())
            for user in users:
                role = await resolve_effective_user_role_name(
                    notification_db,
                    user_id=user.id,
                    entity_id=workspace.entity_id,
                    legacy_role=user.role,
                )
                if not await user_can_read_workspace_by_identity(
                    notification_db,
                    workspace=workspace,
                    entity_id=workspace.entity_id,
                    user_id=user.id,
                    role=role,
                ):
                    continue
                # Routed like every catalogued kind, so the person's own
                # setting for "Strategist proposal" applies (default: bell).
                await notify(
                    workspace.entity_id,
                    user.id,
                    "proposal",
                    notif_title,
                    body=notif_body,
                    link=f"/workspaces/{workspace.id}?tab=chat",
                    workspace_id=workspace.id,
                    idempotency_key=(
                        f"proposal:{proposal.review_id}"
                        if proposal.review_id
                        else None
                    ),
                    meta={
                        "workspace_id": workspace.id,
                        "workspace_name": workspace.name,
                        "review_id": proposal.review_id,
                        "task_ids": task_ids,
                        "task_count": task_count,
                    },
                )
    except Exception:  # noqa: BLE001 — notification is not the Proposal receipt
        logger.debug(
            "Strategist: notification creation failed (non-blocking)",
            exc_info=True,
        )


async def _post_proposal_chat(
    workspace: Workspace,
    proposal: Proposal,
    task_ids: list[str],
    *,
    db: AsyncSession | None = None,
    auto_approved: bool = False,
    policy_denied: bool = False,
    pending_items: Optional[list[dict]] = None,
    auto_approved_action_key: Optional[str] = None,
    execution_review: dict | None = None,
) -> Message | None:
    """Single proposal card in the workspace_main conversation.

    Uses ``message_kind='proposal'`` + ``pending_action`` so the chat
    UI renders [Approve all] [Always approve] [Reject all] buttons while the
    wire contract stays on the canonical approve/always_approve/reject values.
    Fine-grained pick still works through the API (``only_task_ids`` parameter).

    ``pending_items`` carries the non-task items of the cohort that are
    waiting on a human (change kinds / experiments). They ride the same
    card, so a proposal made only of them still gets one — the existing
    ``task_ids`` / ``task_titles`` keys are untouched.

    Per-task display data travels typed, in ``pending_action["tasks"]`` and
    ``meta["proposal"]["tasks"]``: priority as a number, and the predicted
    ``metric_delta`` together with the goal it moves. The frontend renders
    those; it does not parse the message body.

    ``policy_denied=True`` (M8 hard block) posts the informational variant:
    the cohort was auto-rejected by governance policy, so no approval
    buttons are rendered.

    ``auto_approved_action_key`` names the standing grant that authorised an
    auto-execution, so the card says what let it run and where to change it.
    ``None`` with ``auto_approved=True`` means a verified automation origin
    was already authorized — it is not a workspace-wide blanket grant.
    """
    items = [item for item in (pending_items or []) if isinstance(item, dict)]
    goal_ids = {
        str(t.estimated_impact.goal_id)
        for t in proposal.tasks
        if t.estimated_impact
        and t.estimated_impact.goal_id
        and t.estimated_impact.metric_delta is not None
    }
    task_entries = _proposal_task_entries(
        proposal,
        task_ids,
        await _proposal_impact_goals(workspace.entity_id, goal_ids),
        await _proposal_basis_reports(
            workspace.entity_id,
            workspace.id,
            proposal.review_id,
        ),
    )
    auto_approve_label = (
        strategist_action_label(auto_approved_action_key)
        if auto_approved_action_key else None
    )
    auto_approve_reason = (
        f"Auto-approved by your standing approval for “{auto_approve_label}”. "
        "Manage this in Settings → Approval automation."
        if auto_approve_label
        else (
            "Started by an explicitly authorized automation."
        )
    )
    # The owner sees Manor AI's summary and the decisions it needs. Notes are
    # the model's reasoning for the review record, never card text.
    has_decisions = bool(task_ids or proposal.tasks or items)
    if not has_decisions:
        body_lines = [proposal.summary]
    elif policy_denied:
        body_lines = [f"📋 Strategist proposal blocked by governance policy — {proposal.summary}"]
    elif auto_approved:
        body_lines = [f"📋 Strategist proposal auto-approved — {proposal.summary}"]
    else:
        body_lines = [f"📋 Strategist proposal — {proposal.summary}"]
    if proposal.tasks:
        body_lines.append("")
        for entry in task_entries:
            body_lines.append(_proposal_task_body_line(entry))
            if entry.get("rationale"):
                body_lines.append(f"      _{entry['rationale']}_")
    if items:
        body_lines.append("")
        for item in items:
            kind_label = str(item.get("kind") or "item").replace("_", " ")
            body_lines.append(f"  • [{kind_label}] {item.get('summary') or ''}".rstrip())
    # Informational footers, kept as data so the card renders them without
    # fishing them back out of the body.
    footnotes: list[str] = []
    if auto_approved and task_ids:
        footnotes.append(auto_approve_reason)
        body_lines.append("")
        body_lines.append(f"✓ {auto_approve_reason}")
    if policy_denied and task_ids:
        footnotes.append(
            "These tasks were rejected automatically: the workspace governance "
            "policy hard-blocks this action. Review the policy to change this."
        )
        body_lines.append("")
        body_lines.append(f"⛔ {footnotes[-1]}")

    pending_action = (
        {
            "kind": PendingActionKind.APPROVE_PROPOSALS.value,
            "review_id": proposal.review_id,
            "task_ids": task_ids,
            # Kept for older clients and for surfaces that only need labels;
            # ``tasks`` is the typed payload the card actually renders from.
            "task_titles": [t.title for t in proposal.tasks],
            "tasks": task_entries,
            "items": items,
            "options": list(DEFAULT_APPROVAL_OPTIONS),
        }
        if items or (task_ids and not auto_approved and not policy_denied)
        else None
    )
    if pending_action is not None and (auto_approved or policy_denied):
        # Task approval must not hide a different, still-pending change item.
        pending_action["task_ids"] = []
        pending_action["task_titles"] = []
        pending_action["tasks"] = []
    if pending_action is not None:
        pending_action.update(_proposal_combination_options(pending_action))

    if pending_action is not None:
        approval = {
            "status": "pending",
            "source": "operator_review",
            "reason": "This proposal is waiting for your approval.",
        }
    elif policy_denied:
        approval = {
            "status": "rejected",
            "source": "governance_policy",
            "reason": "Workspace governance policy blocked this proposal.",
        }
    elif auto_approved:
        approval = {
            "status": "auto_approved",
            "source": "standing_approval" if auto_approved_action_key else "authorized_automation",
            "reason": auto_approve_reason,
        }
    elif has_decisions:
        approval = {"status": "not_required", "source": "none"}
    else:
        # A plain reply to the person who asked for the review: no approval chip.
        approval = None

    # Auto-approved and policy-denied cards carry no ``pending_action`` at
    # all, yet they render the same task list. ``meta["proposal"]`` is the
    # one place the structured payload always lives.
    meta = {
        "proposal": {
            "review_id": proposal.review_id,
            "summary": proposal.summary,
            "tasks": task_entries,
            "items": items,
            "footnotes": footnotes,
            "approval": approval,
            **({"execution_review": execution_review} if execution_review is not None else {}),
        }
    }

    refs = [{"type": "task", "id": t} for t in task_ids]

    message_kwargs = {
        "entity_id": workspace.entity_id,
        "workspace_id": workspace.id,
        "body": "\n".join(body_lines),
        "message_kind": "proposal",
        "author_kind": "agent",
        "refs": refs,
        "pending_action": pending_action,
        "meta": meta,
        "publish_event": False,
    }
    if db is not None:
        return await chat_service.post_message(db, **message_kwargs)

    try:
        from packages.core.database import async_session

        async with async_session() as card_db:
            message = await chat_service.post_message(card_db, **message_kwargs)
            await card_db.commit()
        await _publish_proposal_chat_message(workspace, message)
        await _notify_proposal_users(
            workspace,
            proposal,
            task_ids,
            items=items,
            auto_approved=auto_approved,
            auto_approved_action_key=auto_approved_action_key,
        )
        return message
    except Exception:  # noqa: BLE001 — legacy reviews remain best effort
        logger.warning("Strategist: failed to post proposal card", exc_info=True)
        return None
