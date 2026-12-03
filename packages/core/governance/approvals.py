"""Unified approval resolution — one decision function every gate calls.

``resolve_approval`` is the single place that answers "allow / deny / needs a
human?" for any gated action, on any plane. It replaces the parallel logic that
lived independently in the runtime tool guard and the dispatcher step gate.

Design invariants (see the redesign RFC):

  * ONE decision. Every gate delegates here instead of re-implementing risk /
    policy / grant checks. Approving once therefore satisfies every gate that
    shares the subject.
  * Permission before consent. Actor role, workspace membership, and delegated
    Agent/tool bindings are hard, non-approvable inputs. They are re-evaluated
    before an approval token or standing grant can be consumed.
  * Hard blocks stay hard. Deny rules, risk ceilings and budget caps cannot
    be overridden by mode changes or human consent.
  * ONE policy model. Every scope inherits the account default and stores only
    its own overrides. Writes require the shared versioned settings service.
  * ONE decision per operation. Durable run/call or source identities keep a
    pending request stable across mode changes and prevent consumed replay.
  * Lifecycle owns cleanup. When an origin (step/task) reaches a terminal state,
    ``resolve_origin_requests`` expires its open requests, so nothing is
    orphaned and counts derive from open requests, not stale messages.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import set_committed_value

from packages.core.constants.approvals import (
    APPROVAL_LIVE_STATUSES,
    HITL_REQUIRED_PAYLOAD_FIELDS,
    PAYLOAD_KEY_SCOPE,
    PAYLOAD_KEY_SCOPE_PROMOTED_FROM,
    ApprovalConsumeOutcome,
    ApprovalOriginKind,
    ApprovalOutcome,
    ApprovalStatus,
    AuthorizeScope,
    HitlType,
)
from packages.core.constants.pending_actions import PendingActionKind
from packages.core.constants.execution import (
    COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY,
)
from packages.core.models.hitl_request import HitlRequest
from packages.core.services.runtime_authorization import (
    AuthorizationRule,
    PermissionDecision,
)
from packages.core.governance.approval_scope import approval_scope_key

logger = logging.getLogger(__name__)

ApprovalContextLoader = Callable[[], Awaitable[dict[str, Any]]]
_APPROVAL_RESOURCE_IDS_CONTEXT_KEY = "_approval_resource_ids"
#: The policy inputs a request was minted on that its columns do not hold, so
#: a later policy change can re-run the very same evaluation for it.
APPROVAL_POLICY_SUBJECT_CONTEXT_KEY = "approval_policy_subject"
# The subject fields a pending request's snapshot keeps beyond its columns:
# the declared effect (impact/category/gate) and the keys whose rules judge it
# (aliases, restrict-only keys, a canonical plan step's raw-resource targets).
_POLICY_SUBJECT_FIELDS = (
    "user_id", "room_id", "operation", "kind", "impact", "category", "gate",
    "action_key_aliases", "restrict_only_keys", "extra_targets",
)
# Subject fields stored as JSON lists and restored as tuples.
_POLICY_SUBJECT_TUPLE_FIELDS = frozenset({"resource_ids", "action_key_aliases", "restrict_only_keys"})


class ApprovalAuthorityError(PermissionError):
    """The actor is not allowed to resolve this HITL request."""

    def __init__(self, decision: PermissionDecision) -> None:
        self.decision = decision
        super().__init__(decision.reason or "HITL resolution permission denied.")


class ApprovalContinuationBindingError(PermissionError):
    """A mirrored approval no longer names its exact durable continuation."""


class ApprovalConsumptionError(RuntimeError):
    """The one-time approval was already consumed by another caller."""

    def __init__(
        self,
        request_id: str,
        outcome: ApprovalConsumeOutcome,
    ) -> None:
        self.request_id = request_id
        self.outcome = outcome
        super().__init__(
            f"Approval {request_id} could not be consumed: {outcome.value}."
        )


def coordinator_outer_approval_id(request: HitlRequest) -> str | None:
    """Return the canonical parent approval for a coordinator-owned tool HITL."""

    from packages.core.constants.execution import (
        COORDINATOR_NESTED_APPROVAL_CONTEXT_VERSION,
        COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY,
    )

    context = request.context if isinstance(request.context, dict) else {}
    binding = context.get(COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY)
    if (
        not isinstance(binding, dict)
        or binding.get("version") != COORDINATOR_NESTED_APPROVAL_CONTEXT_VERSION
    ):
        return None
    outer_id = str(binding.get("request_id") or "").strip()
    return outer_id or None


def is_coordinator_owned_nested_approval(request: HitlRequest) -> bool:
    """Whether this Runtime request must be resolved through its parent card."""

    from packages.core.constants.execution import (
        COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY,
    )

    context = request.context if isinstance(request.context, dict) else {}
    return COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY in context


@dataclass(frozen=True)
class ApprovalSubject:
    """WHAT needs approval — plane-agnostic."""

    entity_id: str
    action_key: Optional[str] = None
    capability_id: Optional[str] = None
    resource_kind: Optional[str] = None
    resource_id: Optional[str] = None
    risk_level: str = "medium"
    kind: str = "action"  # policy "kind" axis (action / subagent / ...)
    requires_approval: bool = False  # step-intrinsic flag
    workspace_id: Optional[str] = None
    resource_ids: tuple[str, ...] = ()
    user_id: Optional[str] = None
    room_id: Optional[str] = None
    account_id: Optional[str] = None
    operation: Optional[str] = None
    impact: Optional[str] = None
    category: Optional[str] = None
    gate: Optional[str] = None
    # ``EXEMPT`` (approval_facts) for a subject with no effect of its own;
    # see ``subject_policy_facts``. ``None`` = compute from the declaration.
    facts: Any = None
    # Plan-step data (never facts): the step's provider and arguments let the
    # subject factory judge a raw tool name by its own factory.
    provider: Optional[str] = None
    arguments: Optional[dict] = None
    # The raw key a canonicalised plan step was named by (rules on it apply).
    action_key_aliases: tuple[str, ...] = ()
    # Keys whose explicit rules may only deny/ask (a relay's own key).
    restrict_only_keys: tuple[str, ...] = ()
    # The raw step's own resource ((kind, id)), kept as an extra target so
    # resource rules on the raw key/resource keep matching.
    extra_targets: tuple[tuple[str, str], ...] = ()


def subject_policy_facts(subject: "ApprovalSubject") -> Any:
    """The one fact builder for an approval subject (``ActionFacts`` or ``EXEMPT``).

    * ``llm``/``subagent`` steps with no action and no capability only think
      or hand off; every tool call they make crosses the runtime gate itself.
      They are ``EXEMPT``: only hard constraints and ``requires_approval`` apply.
    * A runtime subject carries its factory's declared effect.
    * A plan step naming a raw tool is judged by that tool's factory
      (``canonical_step_subject``); anything else reads the declaration.
    """
    from packages.core.governance.approval_facts import EXEMPT, EFFECTLESS_STEP_KINDS, action_facts

    if subject.facts is not None:
        return subject.facts
    if (
        not subject.action_key and not subject.capability_id
        and subject.kind in EFFECTLESS_STEP_KINDS
    ):
        return EXEMPT
    subject = canonical_step_subject(subject)
    facts = action_facts(
        action_key=subject.action_key, capability_id=subject.capability_id,
        resource_kind=subject.resource_kind, resource_id=subject.resource_id,
        resource_ids=subject.resource_ids, account_id=subject.account_id,
        operation=subject.operation, risk_level=subject.risk_level,
        impact=subject.impact, category=subject.category, gate=subject.gate,
        aliases=subject.action_key_aliases, restrict_only_keys=subject.restrict_only_keys,
    )
    if subject.extra_targets:
        from packages.core.governance.approval_policy import ApprovalTarget

        present = {(target.resource_kind, target.resource_id) for target in facts.targets}
        extra = [ApprovalTarget(account_id=subject.account_id, resource_kind=kind, resource_id=rid)
                 for kind, rid in subject.extra_targets if (kind, rid) not in present]
        if extra:
            facts = facts.model_copy(update={"targets": [*facts.targets, *extra]})
    return facts


def canonical_step_subject(subject: "ApprovalSubject") -> "ApprovalSubject":
    """A plan step naming a raw tool becomes the action its factory classifies.

    The canonical action key, the classifier's risk, the resource and the
    declared effect replace the step's own, so facts, hard constraints
    (``decide``) and task rules all judge the same action. The classifier's
    risk is the truth in both directions: a planner-declared risk can neither
    lower nor raise it. The raw key stays an alias beside the classifier's own
    aliases, and the raw resource an extra target, so explicit rules written
    against any of them keep applying.
    Runtime subjects (which carry their factory's effect), declared keys and
    unclassifiable steps are returned unchanged.
    """
    from packages.core.governance.action_effects import declared_action_effect

    if (
        subject.facts is not None or subject.impact is not None or not subject.action_key
        or declared_action_effect(subject.action_key) is not None
    ):
        return subject
    from packages.core.ai.runtime.approval_classifier import runtime_step_policy_action

    action = runtime_step_policy_action(
        subject.action_key, provider=subject.provider, arguments=subject.arguments,
    )
    if action is None:
        return subject
    return replace(
        subject, action_key=action.action_key, risk_level=action.risk_level,
        resource_kind=action.resource_kind or subject.resource_kind,
        resource_id=action.resource_id or subject.resource_id,
        operation=action.operation, impact=action.impact, category=action.category, gate=action.gate,
        action_key_aliases=(*subject.action_key_aliases, subject.action_key, *action.aliases),
        extra_targets=(
            (*subject.extra_targets, (subject.resource_kind or "resource", subject.resource_id))
            if subject.resource_id else subject.extra_targets
        ),
    )


@dataclass(frozen=True)
class ApprovalOrigin:
    """WHERE the block is happening — so the right surface renders/resumes it."""

    kind: str  # an ``ApprovalOriginKind`` value
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    step_id: Optional[str] = None
    plan_id: Optional[str] = None
    task_id: Optional[str] = None
    lease_id: Optional[str] = None  # for lease-origin (mid-execution) dedup
    args_hash: Optional[str] = None  # semantic content, never operation identity
    operation_id: Optional[str] = None
    # Host-owned execution identity; never read from model-authored context.
    workflow_run_id: Optional[str] = None
    context: dict = field(default_factory=dict)
    context_loader: Optional[ApprovalContextLoader] = field(
        default=None,
        repr=False,
        compare=False,
    )

    async def materialize_context(self) -> "ApprovalOrigin":
        """Load card-only context at the point a new HITL row is minted.

        Fields used by :func:`dedup_key_for` must remain in ``context`` or in
        their dedicated origin attributes. The loader is deliberately not run
        for allow/deny decisions or when an existing request is reused.
        """

        if self.context_loader is None:
            return self
        loaded = await self.context_loader()
        return replace(
            self,
            context={**self.context, **dict(loaded or {})},
            context_loader=None,
        )


@dataclass
class ApprovalDecision:
    outcome: ApprovalOutcome
    reason: Optional[str] = None
    matched_rule: Optional[str] = None
    request: Optional[HitlRequest] = None  # present when outcome == needs_human

    @property
    def allowed(self) -> bool:
        return self.outcome is ApprovalOutcome.ALLOW


_HIGH = "high"

#: Payload keys the RECORD LAYER writes, as opposed to copy a producer
#: supplies. Excluded from the "did this card come with copy?" test so that
#: validation stays idempotent — it runs once in ``mint_approval_request`` and
#: again in ``_create_pending_request`` on its own output.
_RECORD_LAYER_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        PAYLOAD_KEY_SCOPE,
        PAYLOAD_KEY_SCOPE_PROMOTED_FROM,
    }
)


def _args_hash(payload: Any) -> str:
    try:
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        blob = str(payload)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


_MAX_DEDUP_KEY_LENGTH = 200


def _bounded_dedup_key(value: str) -> str:
    if len(value) <= _MAX_DEDUP_KEY_LENGTH:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    prefix_length = _MAX_DEDUP_KEY_LENGTH - len(digest) - 1
    return f"{value[:prefix_length]}:{digest}"


def dedup_key_for(subject: ApprovalSubject, origin: ApprovalOrigin) -> str:
    """Deduplicate an operation using its durable execution identity.

    Explicit runtime call IDs and source-derived operation IDs are preferred.
    Lifecycle-only legacy producers retain their existing source keys until
    their owning continuation supplies a durable operation identity.
    """
    if origin.operation_id:
        return _bounded_dedup_key(f"operation:{origin.operation_id}")
    scope = approval_scope_key(subject.action_key, subject.resource_id)
    if subject.resource_ids:
        targets_hash = hashlib.sha256(json.dumps(subject.resource_ids).encode()).hexdigest()[:24]
        scope = f"{scope}:targets:{targets_hash}"
    if subject.resource_kind == "proposal" and subject.resource_id:
        return _bounded_dedup_key(f"proposal:{subject.resource_id}")
    if subject.resource_kind == "proposal_item" and subject.resource_id:
        return _bounded_dedup_key(f"proposal_item:{subject.resource_id}")
    if origin.kind == ApprovalOriginKind.STEP and origin.step_id:
        return _bounded_dedup_key(f"step:{origin.step_id}")
    if origin.kind == ApprovalOriginKind.LEASE and origin.lease_id:
        # One request per (lease, pause reason): a lease can legitimately pause
        # for different reasons (login vs confirm), but re-tripping the SAME
        # reason must reuse the card instead of minting a duplicate.
        pending_kind = str(origin.context.get("pending_kind") or PendingActionKind.HUMAN_INPUT.value)
        return _bounded_dedup_key(f"lease:{origin.lease_id}:{pending_kind}")
    if origin.kind == ApprovalOriginKind.TASK and origin.task_id:
        action = scope or subject.capability_id or subject.resource_kind or "action"
        return _bounded_dedup_key(f"task:{origin.task_id}:{action}")
    if origin.kind == ApprovalOriginKind.OPERATION:
        op_id = str(origin.context.get("draft_id") or origin.message_id or "")
        return _bounded_dedup_key(f"op:{op_id}")
    if origin.kind == ApprovalOriginKind.CHANNEL and origin.message_id:
        return _bounded_dedup_key(f"channel:{origin.message_id}")
    # tool_call (or anything else): scoped subject + conversation + args
    subj = scope or subject.capability_id or subject.resource_kind or "action"
    conv = origin.conversation_id or ""
    ah = origin.args_hash or (_args_hash(origin.context.get("arguments")) if origin.context.get("arguments") else "")
    step_scope = f":step:{origin.step_id}" if origin.step_id else ""
    return _bounded_dedup_key(f"tool:{conv}:{subj}:{ah}{step_scope}")


async def _policy_decision(db, subject: ApprovalSubject, origin: ApprovalOrigin, *, spent_credits: Optional[dict]):
    from packages.core.governance.service import check_step_policy

    user_id = subject.user_id
    if not subject.workspace_id and not subject.room_id and origin.conversation_id:
        from packages.core.models.task import Conversation
        conversation = await db.get(Conversation, origin.conversation_id)
        if conversation is None or str(conversation.entity_id) != subject.entity_id:
            from packages.core.governance.policy import PolicyDecision
            return PolicyDecision(False, reason="Conversation approval owner does not match", matched_rule="approval.owner")
        user_id = conversation.user_id
    return await check_step_policy(
        db, entity_id=subject.entity_id, workspace_id=subject.workspace_id,
        user_id=user_id, room_id=subject.room_id, kind=subject.kind,
        action_key=subject.action_key, resource_id=subject.resource_id,
        resource_kind=subject.resource_kind, resource_ids=subject.resource_ids,
        risk_level=subject.risk_level, capability_id=subject.capability_id,
        account_id=subject.account_id, operation=subject.operation,
        impact=subject.impact, category=subject.category, gate=subject.gate,
        facts=subject_policy_facts(subject),
        spent_credits_per_kind=spent_credits, task_id=origin.task_id,
        workflow_run_id=origin.workflow_run_id, conversation_id=origin.conversation_id,
    )


def _stricter_policy_decision(primary, companion):
    """One decision for an operation that also stands in for a companion operation.

    Deny wins, then ask, then allow; the asks of both stay in the explanation
    so the consent requirements (and their later changes) cover both.
    """
    if not primary.allowed and not primary.pause_for_hitl:
        return primary
    if not companion.allowed and not companion.pause_for_hitl:
        return companion
    base = companion if companion.pause_for_hitl and not primary.pause_for_hitl else primary
    targets = [
        *((primary.explanation or {}).get("target_decisions") or ([primary.explanation] if primary.explanation else [])),
        *((companion.explanation or {}).get("target_decisions") or ([companion.explanation] if companion.explanation else [])),
    ]
    return replace(base, explanation={**(base.explanation or {}), "target_decisions": targets})


async def with_companion_policies(
    db, decision, companion_subjects, *, origin: ApprovalOrigin, spent_credits: Optional[dict] = None,
):
    """``decision`` made stricter by each companion subject's own current policy.

    The one place companions are evaluated, for the first decision and for
    every later recheck of a granted approval's requirements.
    """
    for companion in companion_subjects:
        decision = _stricter_policy_decision(
            decision, await _policy_decision(db, companion, origin, spent_credits=spent_credits),
        )
    return decision


def _consent_requirements(decision) -> list[str]:
    """Only applicable asks matter; unrelated revision changes do not revoke consent."""
    explanation = decision.explanation or {}
    decisions = explanation.get("target_decisions") or [explanation]
    return sorted({json.dumps({key: item.get(key) for key in (
        "scope", "rule_id", "source", "target", "reason_code",
    )}, sort_keys=True, separators=(",", ":")) for item in decisions if item.get("outcome") == "ask"})


def _operation_requirements(decision, subject, *, hitl_type, payload, require_explicit_approval):
    requirements = _consent_requirements(decision)
    if subject.requires_approval or require_explicit_approval or hitl_type != HitlType.AUTHORIZE.value:
        review = {key: value for key, value in (payload or {}).items() if key not in _RECORD_LAYER_PAYLOAD_KEYS}
        requirements.append(json.dumps({
            "source": "human_review", "hitl_type": hitl_type,
            "declared_review": bool(subject.requires_approval),
            "explicit_review": bool(require_explicit_approval),
            "review_digest": hashlib.sha256(json.dumps(review, sort_keys=True, default=str).encode()).hexdigest(),
        }, sort_keys=True, separators=(",", ":")))
    return sorted(requirements)


def _snapshot_value(key: str, value: Any) -> Any:
    if key == "extra_targets":
        return [list(item) for item in value or ()]
    if key in _POLICY_SUBJECT_TUPLE_FIELDS:
        return list(value or ())
    return value


def _snapshot_subject_fields(data: dict) -> dict:
    """Stored snapshot fields back into ``ApprovalSubject`` keyword values."""
    restored = dict(data)
    for key in _POLICY_SUBJECT_TUPLE_FIELDS & restored.keys():
        restored[key] = tuple(restored[key] or ())
    if "extra_targets" in restored:
        restored["extra_targets"] = tuple(tuple(item) for item in restored["extra_targets"] or ())
    return restored


def _policy_subject_snapshot(subject: ApprovalSubject, companions, origin: ApprovalOrigin) -> dict:
    """What the gate decided on, with each subject's declared effect.

    A subject's effect is the one its factory declared (``subject_policy_facts``
    fills it from the declaration when the subject carries none), so a
    re-decision judges the same facts without re-deriving them.
    """

    def effect(item: ApprovalSubject) -> dict:
        facts = subject_policy_facts(item)
        if not hasattr(facts, "impact"):
            return {}  # EXEMPT: no effect of its own
        return {"impact": facts.impact, "category": facts.category, "gate": facts.gate}

    def plain(item: ApprovalSubject) -> dict:
        data = {key: _snapshot_value(key, value) for key, value in item.__dict__.items() if key != "facts"}
        return {**data, **effect(item)}

    return {
        "version": 1,
        "subject": {
            **{key: _snapshot_value(key, getattr(subject, key)) for key in _POLICY_SUBJECT_FIELDS},
            **effect(subject),
        },
        "companions": [plain(item) for item in companions],
        "workflow_run_id": origin.workflow_run_id,
    }


def _policy_subject_from_request(request: HitlRequest) -> tuple[ApprovalSubject, tuple[ApprovalSubject, ...], ApprovalOrigin]:
    """The subject, companions and origin a pending request was decided on.

    Requests minted before the snapshot existed fall back to their columns,
    the requester and the effect stored when the card was minted
    (``approval_facts``); without one, the action key's declaration decides
    (``subject_policy_facts``), never a guess from the key or a stored
    evaluation. Whatever the fallback misses is rechecked when the grant is
    consumed.
    """
    context = request.context if isinstance(request.context, dict) else {}
    snapshot = context.get(APPROVAL_POLICY_SUBJECT_CONTEXT_KEY)
    snapshot = snapshot if isinstance(snapshot, dict) and snapshot.get("version") == 1 else None
    if snapshot is not None:
        extra = _snapshot_subject_fields({
            key: value for key, value in (snapshot.get("subject") or {}).items() if key in _POLICY_SUBJECT_FIELDS
        })
        companions = tuple(
            ApprovalSubject(**_snapshot_subject_fields(item))
            for item in snapshot.get("companions") or ()
        )
        workflow_run_id = snapshot.get("workflow_run_id")
    else:
        stored = context.get("approval_facts") if isinstance(context.get("approval_facts"), dict) else {}
        extra = {"user_id": context.get("requested_by")}
        if stored.get("impact"):
            # The effect the gate judged when it minted the card.
            extra.update(
                impact=stored.get("impact"), category=stored.get("category"), gate=stored.get("gate"),
                action_key_aliases=tuple(stored.get("aliases") or ()),
                restrict_only_keys=tuple(stored.get("restrict_only_keys") or ()),
            )
        companions = ()
        workflow_run_id = None
    subject = ApprovalSubject(
        entity_id=request.entity_id, workspace_id=request.workspace_id,
        action_key=request.action_key, capability_id=request.capability_id,
        resource_kind=request.resource_kind, resource_id=request.resource_id,
        risk_level=request.risk_level or "medium",
        resource_ids=tuple(context.get(_APPROVAL_RESOURCE_IDS_CONTEXT_KEY) or ()),
        account_id=context.get("approval_account_id"),
        **extra,
    )
    origin = ApprovalOrigin(
        kind=request.origin_kind, conversation_id=request.origin_conversation_id,
        message_id=request.origin_message_id, step_id=request.origin_step_id,
        plan_id=request.origin_plan_id, task_id=request.origin_task_id,
        workflow_run_id=workflow_run_id,
    )
    return subject, companions, origin


def is_human_review_requirement(requirement: Any) -> bool:
    try:
        return json.loads(requirement).get("source") == "human_review"
    except (TypeError, ValueError, AttributeError):
        return True  # unreadable: never treat it as policy-only consent


async def current_policy_for_pending_request(db, request: HitlRequest):
    """Re-run the gate's own policy evaluation for a pending request.

    The same ``_policy_decision`` + companion evaluation ``resolve_approval``
    ran when it minted the row, against the policy as it is now.
    """
    subject, companions, origin = _policy_subject_from_request(request)
    spent_credits = None
    if subject.workspace_id:
        from packages.core.budget import get_workspace_spent_credits_per_kind

        spent_credits = await get_workspace_spent_credits_per_kind(db, subject.workspace_id)
    decision = await _policy_decision(db, subject, origin, spent_credits=spent_credits)
    return await with_companion_policies(
        db, decision, companions, origin=origin, spent_credits=spent_credits,
    )


async def resolve_approval(
    db,
    *,
    subject: ApprovalSubject,
    origin: ApprovalOrigin,
    permission_decision: PermissionDecision,
    spent_credits: Optional[dict] = None,
    reason: Optional[str] = None,
    intrinsic_rule: Optional[str] = None,
    intrinsic_reason: Optional[str] = None,
    intrinsic_high_risk_approved: bool = False,
    intrinsic_approval_preauthorized: bool = False,
    policy_hitl_preauthorized: bool = False,
    require_explicit_approval: bool = False,
    hitl_type: str = HitlType.AUTHORIZE.value,
    payload: Optional[dict] = None,
    companion_subjects: tuple[ApprovalSubject, ...] = (),
    preview: bool = False,
) -> ApprovalDecision:
    """The one decision. See module docstring.

    ``preview`` answers the same decision without writing anything: no
    request is minted, expired or claimed. Where the live decision would
    write (a fresh ask, or a grant whose requirements changed) the preview
    reports ``NEEDS_HUMAN`` with no request. A schedule may use it to learn
    which calls of a batch would stop for a human before running any of
    them; the live decision still runs at each call's execution boundary.

    ``companion_subjects`` are operations this one performs on its own later,
    with no gate of their own (e.g. the files a delegated run saves). Each is
    evaluated under the same user's current mode and rules, and the stricter
    outcome decides: a companion that would auto-pass adds nothing, one that
    would ask turns this decision into a card covering it, one that is denied
    denies this operation. Automatic consent is never suspended.

    ``intrinsic_rule``/``intrinsic_reason`` let a plane label its own
    intrinsic (non-policy) trigger — e.g. the runtime guard's
    ``direct_chat_baseline``. Without them, step-plane ``step.*`` names are
    synthesized.

    ``intrinsic_high_risk_approved`` suppresses only the synthetic step-level
    high-risk prompt when an upstream governance action already approved this
    exact operation. Policy HITL/deny decisions and explicit
    ``requires_approval`` flags still apply.

    ``policy_hitl_preauthorized`` can satisfy a mode prompt for the exact
    operation. Explicit policy rules and step review remain authoritative.

    ``intrinsic_approval_preauthorized`` satisfies ``requires_approval`` for a
    verified execution origin. It cannot override permission or hard policy
    decisions, and callers must not use it for explicit human-review nodes.

    ``require_explicit_approval`` suspends automatic consent for this operation
    (for example a Proposal created while Workspace autonomy is paused).
    Permission/policy denials still win; only an exact one-time grant can proceed.

    ``hitl_type``/``payload`` let a caller that knows something this function
    cannot — e.g. the dispatcher gate, which knows the step already failed and
    why — mint an ``error`` card instead of the default ``authorize`` one.
    They are threaded into the mint so the row is written correctly the first
    time; writing them back in a second UPDATE would leave a window where the
    card renders as a bare "needs approval", which is the loop this phase
    exists to kill. Ignored when an existing open request is reused — the card
    already on screen wins.

    ``permission_decision`` is the caller's infra authorization result. A deny
    is final and mints no HITL request; policy and human consent are evaluated
    only inside an already-authorized actor/Agent envelope.
    """
    # 0. Actor / role / agent-binding permission is a hard boundary. HITL is
    # consent inside an existing authority envelope; it can never manufacture
    # authority the actor or delegated agent does not have.
    if not permission_decision.allowed:
        return ApprovalDecision(
            ApprovalOutcome.DENY,
            permission_decision.reason or "Runtime permission denied.",
            permission_decision.matched_rule or AuthorizationRule.DENIED.value,
        )

    if not origin.operation_id:
        operation_id = None
        if origin.kind == ApprovalOriginKind.STEP and origin.step_id:
            operation_id = f"step:{origin.plan_id or ''}:{origin.step_id}"
        elif subject.resource_kind in {"proposal", "proposal_item"} and subject.resource_id:
            operation_id = f"{subject.resource_kind}:{subject.resource_id}"
        elif origin.kind == ApprovalOriginKind.OPERATION and origin.context.get("draft_id"):
            operation_id = f"draft:{origin.context['draft_id']}"
        elif origin.kind == ApprovalOriginKind.CHANNEL and origin.message_id:
            operation_id = f"channel:{origin.message_id}"
        if operation_id:
            origin = replace(origin, operation_id=operation_id)

    # One subject for facts, hard constraints, task rules and the request row.
    subject = canonical_step_subject(subject)
    decision = await _policy_decision(db, subject, origin, spent_credits=spent_credits)
    decision = await with_companion_policies(
        db, decision, companion_subjects, origin=origin, spent_credits=spent_credits,
    )

    # 1. Hard block — never approvable, no request minted.
    if not decision.allowed and not decision.pause_for_hitl:
        return ApprovalDecision(
            ApprovalOutcome.DENY,
            decision.reason,
            decision.matched_rule,
        )

    current_requirements = set(_operation_requirements(decision, subject,
        hitl_type=hitl_type, payload=payload, require_explicit_approval=require_explicit_approval))
    # Existing decisions belong to an operation, not to the current mode. A
    # relaxed default never approves a pending request here; a policy write
    # re-decides pending policy asks through the normal decision path instead
    # (``approval_policy_reevaluation``).
    key = dedup_key_for(subject, origin)
    req = await _find_operation_request(db, subject.entity_id, key) if origin.operation_id else await _find_open_request(db, subject.entity_id, key)
    if req is not None:
        # A row minted before canonicalisation keeps the step's raw identity.
        # (The subject may arrive canonicalised already: its aliases and
        # extra targets carry the raw step identity.)
        raw_resources = {rid for _kind, rid in subject.extra_targets}
        same_identity = (
            req.action_key == subject.action_key and req.resource_id == subject.resource_id
        ) or (
            req.action_key in subject.action_key_aliases
            and (req.resource_id in raw_resources or (req.resource_id is None and not raw_resources))
        )
        if origin.operation_id and (
            not same_identity
            or (req.context or {}).get("args_hash") != origin.args_hash
        ):
            return ApprovalDecision(ApprovalOutcome.DENY, "The operation payload changed", "approval.operation_changed", req)
        if req.status in {ApprovalStatus.CONSUMED, ApprovalStatus.EXPIRED}:
            return ApprovalDecision(ApprovalOutcome.DENY, "This operation cannot be replayed", "approval.operation_terminal", req)
        if req.status == ApprovalStatus.GRANTED:
            if getattr(req, "hitl_type", None) == HitlType.ERROR.value:
                return ApprovalDecision(ApprovalOutcome.DENY,
                    "Retry the failed step through its recovery decision", "approval.operation_terminal", req)
            approved_requirements = set((req.context or {}).get("approval_requirements") or [])
            if current_requirements.issubset(approved_requirements):
                return ApprovalDecision(ApprovalOutcome.ALLOW, "operator approved", req.matched_rule, req)
            if preview:
                # The live decision expires this grant and asks again.
                return ApprovalDecision(ApprovalOutcome.NEEDS_HUMAN, req.reason, req.matched_rule)
            req.status = ApprovalStatus.EXPIRED.value
            req.resolved_reason = "approval_requirements_changed"
            from packages.core.services.task_agent_loop_hitl import wake_run_for_closed_request
            await wake_run_for_closed_request(db, req)
            await db.flush()
            req = None
        if req is not None:
            if req.status == ApprovalStatus.DENIED:
                return ApprovalDecision(ApprovalOutcome.DENY, req.reason or "operator rejected", req.matched_rule, req)
            return ApprovalDecision(ApprovalOutcome.NEEDS_HUMAN, req.reason, req.matched_rule, req)

    # Ordinary action consent comes entirely from the inherited evaluator.
    # Intrinsic gates are reserved for explicitly declared human/review nodes.
    applicable = (decision.explanation or {}).get("target_decisions") or [decision.explanation or {}]
    exact_grant_covers_baseline = policy_hitl_preauthorized and all(
        item.get("source") == "mode" for item in applicable if item.get("outcome") == "ask"
    ) and bool(decision.explanation)
    policy_hitl_needs_human = bool(decision.pause_for_hitl and not exact_grant_covers_baseline)
    needs_human = bool(
        require_explicit_approval
        or policy_hitl_needs_human
        or (subject.requires_approval and not intrinsic_approval_preauthorized)
        or hitl_type not in {HitlType.AUTHORIZE.value, HitlType.ERROR.value}
    )
    if not needs_human:
        return ApprovalDecision(ApprovalOutcome.ALLOW, decision.reason, decision.matched_rule)

    # Name the trigger so the caller can render the right card and pick the
    # right error type. A real policy HITL rule wins; otherwise the caller's
    # intrinsic label applies, falling back to synthetic "step.*" names —
    # parity with the pre-unification dispatcher gates, which the blueprint
    # report and the dispatcher tests key off ("step.*" ⇒ intrinsic step
    # approval, any other rule ⇒ a governance policy pause).
    subj = subject.action_key or subject.capability_id or subject.resource_kind or "action"
    if policy_hitl_needs_human and decision.matched_rule:
        hitl_rule, hitl_reason = decision.matched_rule, decision.reason
    elif intrinsic_rule:
        hitl_rule = intrinsic_rule
        hitl_reason = intrinsic_reason or f"Approval required for {subj!r}."
    elif subject.requires_approval:
        hitl_rule = "step.requires_approval"
        hitl_reason = f"Step requires operator approval before dispatching {subj!r}."
    else:  # subject.risk_level == high
        hitl_rule = "step.high_risk"
        hitl_reason = f"High-risk step needs one-time operator approval before dispatching {subj!r}."

    # A human approval needs a surface to render on: for steps that surface is
    # the workspace chat; for tool calls the conversation itself; for an
    # ad-hoc step (no Workspace) owned by a user, that user's own approval
    # page, which only they may answer (``requested_by``). A subject with
    # none of these has nowhere to show a card, so signal needs_human with NO
    # request — the caller fails closed rather than minting an unresolvable,
    # orphaned row.
    owner_surface = bool(
        origin.kind == ApprovalOriginKind.STEP.value
        and subject.user_id
        and (origin.context or {}).get("requested_by") == subject.user_id
    )
    if preview or (not subject.workspace_id and not origin.conversation_id and not owner_surface):
        return ApprovalDecision(
            ApprovalOutcome.NEEDS_HUMAN,
            hitl_reason,
            hitl_rule,
        )

    materialized_origin = await origin.materialize_context()
    materialized_origin = replace(materialized_origin, context={
        **materialized_origin.context,
        "approval_requirements": sorted(current_requirements),
        "policy_evaluation": decision.explanation,
        **({"approval_facts": decision.facts.model_dump(mode="json")}
           if hasattr(decision.facts, "model_dump") else {}),
        APPROVAL_POLICY_SUBJECT_CONTEXT_KEY: _policy_subject_snapshot(subject, companion_subjects, origin),
    })
    req = await _create_pending_request(
        db,
        subject=subject,
        origin=materialized_origin,
        dedup_key=key,
        reason=reason or hitl_reason,
        matched_rule=hitl_rule,
        # Defaults to "authorize": this function IS the authorization
        # decision, so absent a caller that knows better every request it
        # mints is by construction an "authorize" ask.
        hitl_type=hitl_type,
        payload=payload,
    )
    return ApprovalDecision(
        ApprovalOutcome.NEEDS_HUMAN,
        req.reason,
        req.matched_rule,
        req,
    )


# ── request lifecycle ──────────────────────────────────────────────


async def find_requests_by_dedup(db, *, entity_id: str, dedup_key: str):
    """ALL requests ever minted for a dedup key, newest first — for callers
    whose semantics depend on terminal history (e.g. provider approvals:
    an already-decided registration must not re-mint)."""
    return (
        (
            await db.execute(
                select(HitlRequest)
                .where(
                    HitlRequest.entity_id == entity_id,
                    HitlRequest.dedup_key == dedup_key,
                )
                .order_by(HitlRequest.created_at.desc())
            )
        )
        .scalars()
        .all()
    )


def validate_hitl_payload(hitl_type: str, payload: Optional[dict]) -> dict:
    """Reject a card that cannot answer what / why / what-to-do.

    Empty payload is allowed and skips the required-field check: callers
    predating the type system still render from ``reason``. Once every
    producer supplies a payload this should become unconditional — drop the
    early return and require ``HITL_REQUIRED_PAYLOAD_FIELDS`` for every
    minted request.

    ``authorize`` always comes back carrying a ``scope``, empty payload or
    not. The two affirmative buttons on an approval card ask two different
    questions (this instance vs. a standing capability grant) and the record
    never said which; defaulting here — at the ONE place a payload is
    normalized — means every authorize row answers that, and no producer has
    to know the field exists.

    Exported (not underscored) because the record layer's rule has to be
    enforceable by producers that build a CARD without minting a row — the
    workspace-operation review card is one — or "``review`` requires a diff"
    holds only on the path nothing takes.
    """
    validated = dict(payload or {})
    # "Did the producer supply copy?" — which is what the required-field
    # contract is about. The record layer stamps keys of its own (scope, and
    # the promotion bookkeeping); counting those as producer copy would make
    # validation non-idempotent, and this function runs twice on the mint path.
    substantive = {key: value for key, value in validated.items() if key not in _RECORD_LAYER_PAYLOAD_KEYS}
    if substantive:
        required = HITL_REQUIRED_PAYLOAD_FIELDS.get(hitl_type, ())
        missing = [key for key in required if not substantive.get(key)]
        if missing:
            raise ValueError(f"hitl_type={hitl_type!r} payload missing required field(s): {', '.join(missing)}")
    if hitl_type == HitlType.AUTHORIZE.value:
        scope = str(validated.get(PAYLOAD_KEY_SCOPE) or "").strip()
        if scope and scope not in AuthorizeScope.values():
            raise ValueError(
                f"authorize payload has unknown scope {scope!r}; expected one of {AuthorizeScope.values()}"
            )
        # A request is minted because someone asked to do ONE thing. Standing
        # scope is only ever reached by promotion (see grant_approval), never
        # by a producer declaring it up front.
        validated[PAYLOAD_KEY_SCOPE] = scope or AuthorizeScope.ACTION.value
    return validated


#: Back-compat alias — this module used the private spelling before the
#: card-only producers needed it.
_validate_hitl_payload = validate_hitl_payload


async def mint_approval_request(
    db,
    *,
    subject: ApprovalSubject,
    origin: ApprovalOrigin,
    dedup_key: Optional[str] = None,
    reason: Optional[str] = None,
    matched_rule: Optional[str] = None,
    hitl_type: str = HitlType.AUTHORIZE.value,
    payload: Optional[dict] = None,
) -> HitlRequest:
    """Find-open-or-create for planes that mint requests outside a policy
    decision (e.g. provider-required approvals). Dedup semantics match
    resolve_approval's.

    ``hitl_type``/``payload`` say what kind of human involvement this is and
    carry the copy that answers what / why / what-to-do. They are validated
    at the record layer's single mint entry point, so an unanswerable card
    is never written in the first place.
    """
    key = dedup_key or dedup_key_for(subject, origin)
    # Validate BEFORE the find-open short-circuit: a malformed payload is a
    # programming error and must surface whether or not an open request for
    # this key happens to already exist.
    validated_payload = _validate_hitl_payload(hitl_type, payload)
    existing = await _find_open_request(db, subject.entity_id, key)
    if existing is not None:
        return existing
    materialized_origin = await origin.materialize_context()
    return await _create_pending_request(
        db,
        subject=subject,
        origin=materialized_origin,
        dedup_key=key,
        reason=reason,
        matched_rule=matched_rule,
        hitl_type=hitl_type,
        payload=validated_payload,
    )


async def _find_operation_request(db, entity_id: str, dedup_key: str):
    return (await db.execute(select(HitlRequest).where(
        HitlRequest.entity_id == entity_id, HitlRequest.dedup_key == dedup_key,
    ).order_by(HitlRequest.created_at.desc(), HitlRequest.id.desc()).limit(1).with_for_update())).scalar_one_or_none()


async def _find_open_request(
    db,
    entity_id: str,
    dedup_key: str,
    *,
    for_update: bool = False,
) -> Optional[HitlRequest]:
    """The active request for a subject: still-pending OR granted-but-unconsumed.
    A granted request must remain findable so the next resolve honors it (else
    the grant is invisible and the gate re-requests — the loop we're fixing)."""
    stmt = (
        select(HitlRequest)
        .where(
            HitlRequest.entity_id == entity_id,
            HitlRequest.dedup_key == dedup_key,
            HitlRequest.status.in_([s.value for s in APPROVAL_LIVE_STATUSES]),
        )
        .order_by(HitlRequest.created_at.desc())
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


#: ``context`` key holding the shape of an authorization question: whether
#: "always" is offered and which answer is recommended (see always_allow).
AUTHORIZATION_DECISION_CONTEXT_KEY = "decision"


async def _authorization_decision(db, *, subject, origin, context: dict) -> Optional[dict]:
    """Shape the question at mint time; a failure leaves the plain card.

    "Always" is offered where a saved allow rule is what lets the same action
    through next time: a tool call the policy gate raised. A provider's own
    confirmation is not governed by those rules.
    """
    from packages.core.governance.always_allow import authorization_decision

    facts = context.get("approval_facts") if isinstance(context.get("approval_facts"), dict) else {}
    standing = (
        origin.kind == ApprovalOriginKind.TOOL_CALL.value
        and context.get("kind") != "provider"
    )
    try:
        async with db.begin_nested():
            return await authorization_decision(
                db, entity_id=subject.entity_id, workspace_id=subject.workspace_id,
                action_key=subject.action_key, impact=facts.get("impact"),
                category=facts.get("category"), standing=standing,
            )
    except Exception:  # noqa: BLE001 - the question still goes out with its defaults
        logger.warning("approval: could not shape the authorization question", exc_info=True)
        return None


async def _create_pending_request(
    db,
    *,
    subject: ApprovalSubject,
    origin: ApprovalOrigin,
    dedup_key: str,
    reason: Optional[str],
    matched_rule: Optional[str],
    hitl_type: str = HitlType.AUTHORIZE.value,
    payload: Optional[dict] = None,
) -> HitlRequest:
    # Validated here as well as in mint_approval_request: this is the one
    # function that actually constructs the row, so every creating path —
    # including resolve_approval's — passes through this check.
    payload = _validate_hitl_payload(hitl_type, payload)
    context = dict(origin.context or {})
    if origin.args_hash:
        context["args_hash"] = origin.args_hash
    if origin.operation_id:
        context["operation_id"] = origin.operation_id
    context["approval_account_id"] = subject.account_id
    # Only the server's classified subject may define a multi-resource grant.
    # Origin context can contain user/tool data and must not widen promotion.
    context.pop(_APPROVAL_RESOURCE_IDS_CONTEXT_KEY, None)
    if subject.resource_ids:
        context[_APPROVAL_RESOURCE_IDS_CONTEXT_KEY] = list(subject.resource_ids)
    if hitl_type == HitlType.AUTHORIZE.value and subject.action_key:
        decision = await _authorization_decision(db, subject=subject, origin=origin, context=context)
        if decision is not None:
            context[AUTHORIZATION_DECISION_CONTEXT_KEY] = decision
    req = HitlRequest(
        entity_id=subject.entity_id,
        workspace_id=subject.workspace_id,
        action_key=subject.action_key,
        capability_id=subject.capability_id,
        resource_kind=subject.resource_kind,
        resource_id=subject.resource_id,
        risk_level=subject.risk_level,
        origin_kind=origin.kind,
        origin_conversation_id=origin.conversation_id,
        origin_message_id=origin.message_id,
        origin_step_id=origin.step_id,
        origin_plan_id=origin.plan_id,
        origin_task_id=origin.task_id,
        status=ApprovalStatus.PENDING.value,
        dedup_key=dedup_key,
        reason=reason,
        matched_rule=matched_rule,
        hitl_type=hitl_type,
        payload=payload,
        context=context,
    )
    try:
        # A dedup race is local to this insert.  Keep it inside a SAVEPOINT so
        # losing the partial-unique-index race cannot roll back the caller's
        # Task/Plan/Lease locks or mutations (lease_needs_human relies on those
        # ownership fences while it links the winning request).
        async with db.begin_nested():
            db.add(req)
            await db.flush()
    except IntegrityError:
        # Lost a race to the partial-unique dedup index — reuse the winner.
        existing = await _find_open_request(db, subject.entity_id, dedup_key)
        if existing is not None:
            return existing
        raise
    # Ledger (M1): a NEW pending request was minted (reuse paths return above).
    from packages.core.ledger import adapters as ledger_adapters
    from packages.core.ledger import event_types as ledger_et

    await ledger_adapters.record_approval_event(db, req, ledger_et.APPROVAL_REQUESTED)
    await _supersede_earlier_turn_requests(db, req)
    return req


def _runtime_turn(request: HitlRequest) -> str:
    """The run (one Chat turn) that minted a tool-call request: ``runtime:<run>:call:<call>``."""
    operation_id = str((request.context or {}).get("operation_id") or "")
    return operation_id.split(":call:", 1)[0] if operation_id.startswith("runtime:") else ""


async def _supersede_earlier_turn_requests(db, request: HitlRequest) -> None:
    """A Chat Agent asking again for the same action closes its earlier turn's card.

    The user moved on from that turn; its card shows content the Agent has
    since replaced, and approving it would run the stale version beside the
    new one. Cards raised within one turn (several files, say) all stay.
    """
    turn = _runtime_turn(request)
    if (
        not turn or request.origin_kind != ApprovalOriginKind.TOOL_CALL.value
        or not request.origin_conversation_id or request.origin_task_id
    ):
        return
    tool = (request.context or {}).get("tool")
    rows = (await db.execute(select(HitlRequest).where(
        HitlRequest.entity_id == request.entity_id,
        HitlRequest.origin_conversation_id == request.origin_conversation_id,
        HitlRequest.origin_kind == ApprovalOriginKind.TOOL_CALL.value,
        HitlRequest.origin_task_id.is_(None),
        HitlRequest.status == ApprovalStatus.PENDING.value,
        HitlRequest.action_key == request.action_key,
        HitlRequest.id != request.id,
    ))).scalars().all()
    stale = [
        row.id for row in rows
        if (row.context or {}).get("tool") == tool and _runtime_turn(row) not in {"", turn}
    ]
    if not stale:
        return
    from packages.core.ai.runtime.approval_service import cancel_pending_runtime_approvals

    await cancel_pending_runtime_approvals(
        db, conversation_id=request.origin_conversation_id, entity_id=request.entity_id,
        user_id=None, hitl_ids=stale, reason="superseded",
    )


async def grant_approval(
    db,
    request: HitlRequest,
    *,
    by_user_id: Optional[str],
    via: str,
    standing: bool = False,
    changed_by: Optional[str] = None,
    authority_prechecked: bool = False,
) -> HitlRequest:
    """Approve a request.

    ``standing=True`` is the **promotion**: the request was minted at
    ``authorize`` scope ``action`` — "may I do this one thing, with the
    content you just read?" — and the user answered a bigger question,
    "you may do this class of thing from now on". It writes the subject into
    the workspace policy auto-approve set (the unified "Always" store both
    planes honor) and records the widened scope on the row, so the audit
    trail says which of the two questions was actually answered.

    The promotion is never second-guessed by capability class after the actor's
    ``manage_standing_grants`` authority is verified. ``never_allow`` remains
    the governance hard block.

    ``authority_prechecked`` is reserved for internal lifecycle mirrors whose
    parent decision already performed the same authority check. User-facing
    entry points must leave it false so this state transition remains the
    enforcement backstop.
    """
    if standing:
        raise ValueError("Always approval requires a versioned approval-settings command")
    if is_coordinator_owned_nested_approval(request):
        raise ApprovalContinuationBindingError(
            "Resolve this delegated approval through its canonical Task approval."
        )
    if standing and str(request.hitl_type or "").strip().lower() != HitlType.AUTHORIZE.value:
        raise ValueError("standing approval is only valid for authorize requests")
    if request.status not in APPROVAL_LIVE_STATUSES:
        return request
    if not authority_prechecked:
        from packages.core.services.runtime_authorization import (
            authorize_hitl_resolution,
        )

        authority = await authorize_hitl_resolution(
            db,
            request=request,
            by_user_id=by_user_id,
            standing=standing,
        )
        if not authority.allowed:
            raise ApprovalAuthorityError(authority)
    request.status = ApprovalStatus.GRANTED.value
    request.decided_by_user_id = by_user_id
    request.decided_at = datetime.now(timezone.utc)
    request.decided_via = via
    request.resolved_reason = "approved"

    from packages.core.ledger import adapters as ledger_adapters
    from packages.core.ledger import event_types as ledger_et

    await ledger_adapters.record_approval_event(
        db,
        request,
        ledger_et.APPROVAL_GRANTED,
        actor_id=by_user_id,
    )
    return request


async def deny_approval(
    db,
    request: HitlRequest,
    *,
    by_user_id: Optional[str],
    via: str,
    reason: Optional[str] = None,
    authority_prechecked: bool = False,
) -> HitlRequest:
    if is_coordinator_owned_nested_approval(request):
        raise ApprovalContinuationBindingError(
            "Resolve this delegated approval through its canonical Task approval."
        )
    if request.status not in (ApprovalStatus.PENDING,):
        return request
    if not authority_prechecked:
        from packages.core.services.runtime_authorization import (
            authorize_hitl_resolution,
        )

        authority = await authorize_hitl_resolution(
            db,
            request=request,
            by_user_id=by_user_id,
        )
        if not authority.allowed:
            raise ApprovalAuthorityError(authority)
    request.status = ApprovalStatus.DENIED.value
    request.decided_by_user_id = by_user_id
    request.decided_at = datetime.now(timezone.utc)
    request.decided_via = via
    request.resolved_reason = "rejected"
    if reason:
        request.reason = reason
    from packages.core.services.approval_staged_outputs import settle_staged_outputs

    # What the run made for this approval is deleted with the refusal.
    await settle_staged_outputs(db, request)

    from packages.core.ledger import adapters as ledger_adapters
    from packages.core.ledger import event_types as ledger_et

    await ledger_adapters.record_approval_event(
        db,
        request,
        ledger_et.APPROVAL_DENIED,
        actor_id=by_user_id,
    )
    return request


async def _claim_granted_approval_row(
    db,
    *,
    request_id: str,
    consumed_at: datetime,
) -> tuple[ApprovalConsumeOutcome, str | None, datetime | None]:
    """Compare-and-swap one grant without holding a cross-resource lock.

    PostgreSQL rechecks the ``status = granted`` predicate after a concurrent
    updater commits.  Consequently exactly one transaction receives a row from
    ``RETURNING``; every contender observes the winner's terminal state.
    """

    claimed = await db.execute(
        update(HitlRequest)
        .where(
            HitlRequest.id == request_id,
            HitlRequest.status == ApprovalStatus.GRANTED.value,
        )
        .values(
            status=ApprovalStatus.CONSUMED.value,
            consumed_at=consumed_at,
        )
        .returning(HitlRequest.status, HitlRequest.consumed_at)
        .execution_options(synchronize_session=False)
    )
    claimed_row = claimed.one_or_none()
    if claimed_row is not None:
        return (
            ApprovalConsumeOutcome.CONSUMED,
            claimed_row.status,
            claimed_row.consumed_at,
        )

    current = await db.execute(
        select(HitlRequest.status, HitlRequest.consumed_at).where(
            HitlRequest.id == request_id,
        )
    )
    current_row = current.one_or_none()
    if current_row is None:
        return ApprovalConsumeOutcome.NOT_GRANTED, None, None
    if current_row.status == ApprovalStatus.CONSUMED.value:
        return (
            ApprovalConsumeOutcome.ALREADY_CONSUMED,
            current_row.status,
            current_row.consumed_at,
        )
    return (
        ApprovalConsumeOutcome.NOT_GRANTED,
        current_row.status,
        current_row.consumed_at,
    )


def _set_approval_snapshot_value(request: HitlRequest, key: str, value: Any) -> None:
    """Refresh an ORM object without scheduling an unconditional UPDATE."""

    if hasattr(request, "_sa_instance_state"):
        set_committed_value(request, key, value)
    else:  # Lightweight request doubles used by boundary unit tests.
        setattr(request, key, value)


async def claim_approval_consumption(
    db,
    request: HitlRequest,
) -> ApprovalConsumeOutcome:
    """Atomically claim a one-time approval for the current transaction.

    This function does not commit.  A caller immediately preceding provider
    I/O must commit the winning claim before performing that I/O, and may
    proceed only when ``CONSUMED`` is returned.
    """

    consumed_at = datetime.now(timezone.utc)
    outcome, current_status, persisted_consumed_at = (
        await _claim_granted_approval_row(
            db,
            request_id=request.id,
            consumed_at=consumed_at,
        )
    )
    if current_status is not None:
        _set_approval_snapshot_value(request, "status", current_status)
        _set_approval_snapshot_value(
            request,
            "consumed_at",
            persisted_consumed_at,
        )
    if outcome is not ApprovalConsumeOutcome.CONSUMED:
        return outcome

    from packages.core.ledger import adapters as ledger_adapters
    from packages.core.ledger import event_types as ledger_et

    await ledger_adapters.record_approval_event(
        db,
        request,
        ledger_et.APPROVAL_CONSUMED,
    )
    # A Runtime tool preflight may be capturing the exact server-owned grant
    # that authorized its next provider call. This is emitted from the unified
    # consumption boundary, never reconstructed from a model-authored token.
    from packages.core.ai.runtime.tool_effect_intents import (
        runtime_record_consumed_approval_request_id,
    )

    runtime_record_consumed_approval_request_id(request.id)
    return outcome


async def consume_approval(db, request: HitlRequest) -> HitlRequest:
    """Spend a one-time grant, preserving the historical success return type.

    The legacy no-op for a request that is not granted remains compatible, but
    a replay of an already consumed grant is explicit instead of silently
    looking successful. Callers that must authorize external I/O should use
    :func:`claim_approval_consumption` and branch on every outcome directly.
    """

    outcome = await claim_approval_consumption(db, request)
    if outcome is ApprovalConsumeOutcome.ALREADY_CONSUMED:
        raise ApprovalConsumptionError(request.id, outcome)
    return request


async def resolve_origin_requests(
    db,
    *,
    step_id: Optional[str] = None,
    task_id: Optional[str] = None,
    plan_id: Optional[str] = None,
    reason: str = "origin_terminal",
    exclude_request_ids: Optional[set[str]] = None,
) -> int:
    """Expire every OPEN request attached to a terminal origin — the fix for
    orphaned cards. Covers granted-but-unconsumed rows too: once the origin
    is terminal nothing may run anymore, so a lingering grant must be revoked
    (fail safe) rather than left findable forever. Returns how many closed."""
    from packages.core.constants.execution import (
        COORDINATOR_NESTED_APPROVAL_CONTEXT_KEY,
        COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY,
    )

    conds = []
    if step_id:
        conds.append(HitlRequest.origin_step_id == step_id)
        conds.append(
            HitlRequest.context[COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY][
                "parent_step_id"
            ].astext
            == step_id
        )
    if task_id:
        conds.append(HitlRequest.origin_task_id == task_id)
        conds.append(
            HitlRequest.context[COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY][
                "task_id"
            ].astext
            == task_id
        )
    if plan_id:
        from packages.core.models.execution import ExecutionStep

        conds.append(HitlRequest.origin_plan_id == plan_id)
        # Runtime tool approvals are minted with the child Step id before the
        # coordinator can attach its outer-link context. Plan-terminal cleanup
        # must still find that markerless request after a crash in between.
        conds.append(
            HitlRequest.origin_step_id.in_(
                select(ExecutionStep.id).where(ExecutionStep.plan_id == plan_id)
            )
        )
        conds.append(
            HitlRequest.context[COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY][
                "plan_id"
            ].astext
            == plan_id
        )
    if not conds:
        return 0
    from sqlalchemy import or_

    preserved = {str(item) for item in (exclude_request_ids or set()) if item}
    discovery = (
        select(HitlRequest.id, HitlRequest.context)
        .where(
            HitlRequest.status.in_([s.value for s in APPROVAL_LIVE_STATUSES]),
            or_(*conds),
        )
        .order_by(HitlRequest.id)
    )
    if preserved:
        discovery = discovery.where(HitlRequest.id.not_in(sorted(preserved)))
    discovered = list((await db.execute(discovery)).all())
    candidate_ids = {str(row.id) for row in discovered}
    for row in discovered:
        context = row.context if isinstance(row.context, dict) else {}
        nested_binding = context.get(COORDINATOR_NESTED_APPROVAL_CONTEXT_KEY)
        outer_binding = context.get(COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY)
        if isinstance(nested_binding, dict):
            linked_id = str(nested_binding.get("request_id") or "").strip()
            if linked_id:
                candidate_ids.add(linked_id)
        if isinstance(outer_binding, dict):
            linked_id = str(outer_binding.get("request_id") or "").strip()
            if linked_id:
                candidate_ids.add(linked_id)
    candidate_ids.difference_update(preserved)
    if not candidate_ids:
        return 0
    # Discovery grants no mutation authority. Reacquire the complete linked
    # request set in one stable id order so reciprocal outer/nested cleanup
    # cannot deadlock by each locking one half of the pair first.
    rows = list((await db.execute(
        select(HitlRequest)
        .where(
            HitlRequest.id.in_(sorted(candidate_ids)),
            HitlRequest.status.in_([s.value for s in APPROVAL_LIVE_STATUSES]),
        )
        .order_by(HitlRequest.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().all())
    now = datetime.now(timezone.utc)
    if rows:
        from packages.core.ledger import adapters as ledger_adapters
        from packages.core.ledger import event_types as ledger_et
    for r in rows:
        r.status = ApprovalStatus.EXPIRED.value
        r.resolved_reason = reason
        r.decided_at = now
        from packages.core.services.task_agent_loop_hitl import wake_run_for_closed_request
        await wake_run_for_closed_request(db, r)
        # Ledger (M1): an origin-expired request is a workspace fact too.
        await ledger_adapters.record_approval_event(db, r, ledger_et.APPROVAL_EXPIRED)
    return len(rows)


async def count_open_requests(db, *, workspace_id: str) -> int:
    """Badge count = open, still-attached requests for the workspace."""
    rows = list((await db.execute(
        select(HitlRequest).where(
            HitlRequest.workspace_id == workspace_id,
            HitlRequest.status == ApprovalStatus.PENDING,
            ~HitlRequest.context.has_key(  # type: ignore[attr-defined]
                COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY
            ),
        )
    )).scalars().all())
    return len(rows)


def open_requests_by_workspace_query(workspace_ids: list[str]):
    """``(workspace_id, count)`` of open requests per Workspace, as a select.

    A list can run it together with its other counts in one statement.
    """
    from sqlalchemy import func

    return select(HitlRequest.workspace_id, func.count().label("count")).where(
        HitlRequest.workspace_id.in_(workspace_ids),
        HitlRequest.status == ApprovalStatus.PENDING,
        ~HitlRequest.context.has_key(  # type: ignore[attr-defined]
            COORDINATOR_OUTER_APPROVAL_CONTEXT_KEY
        ),
    ).group_by(HitlRequest.workspace_id)


async def count_open_requests_by_workspace(
    db,
    *,
    workspace_ids: list[str],
) -> dict[str, int]:
    """Batch variant for the workspace-list sidebar stats."""
    if not workspace_ids:
        return {}
    return {
        str(workspace_id or ""): int(count)
        for workspace_id, count in (await db.execute(open_requests_by_workspace_query(workspace_ids))).all()
    }
