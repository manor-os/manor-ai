"""Durable delivery propagation. Source snapshots and target upgrades commit atomically.

The outbox is separate from the delivery row so capturing a source upgrade does
not lock customer rows in reverse order. Workers lock source -> target ->
delivery; customer decisions lock target -> delivery. No token is persisted.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import logging

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from packages.core.blueprints.freshness import (
    BLUEPRINT_ID_KEY, BLUEPRINT_VERSION_KEY, blueprint_content_fingerprint, installed_blueprint_record,
)
from packages.core.models.base import generate_ulid
from packages.core.models.client_delivery import ClientWorkspaceDelivery, DeliverySyncUpdate
from packages.core.models.user import User

logger = logging.getLogger(__name__)
OPEN = ("pending", "waiting", "retrying", "needs_attention", "failed")
#: A source that went back to an older release keeps each client's snapshot
#: under this trigger, held: going back changes only the source (R11). The
#: provider takes a client back on purpose, through that client's delivery.
DOWNGRADE_TRIGGER_PREFIX = "downgrade:"
#: ``content_release`` key: the source Workspace's installed version when the
#: release this delivery holds was taken from it (None: unknown, such as a file
#: the provider sent or a source that is not from a Blueprint).
SOURCE_VERSION_KEY = "source_version"
#: Unsent snapshots a source that went back supersedes when they are newer.
_UNSENT = (*OPEN, "parked")


def not_held_downgrade():
    """Snapshots a client may still be sent: every one but a held downgrade."""
    return ~DeliverySyncUpdate.trigger_id.startswith(DOWNGRADE_TRIGGER_PREFIX)


def resumable():
    """The snapshots resuming or accepting may send again: not held, and not
    one a source that went back left behind (superseded)."""
    return not_held_downgrade() & (DeliverySyncUpdate.status != "superseded")


async def version_sent(db, row):
    """The source version of the release this delivery holds, or None when
    unknown. Rows from before ``SOURCE_VERSION_KEY`` fall back to the newest
    snapshot it was sent."""
    release = row.content_release or {}
    if SOURCE_VERSION_KEY in release:
        return release[SOURCE_VERSION_KEY]
    return await db.scalar(select(DeliverySyncUpdate.source_version).where(
        DeliverySyncUpdate.delivery_id == row.id, DeliverySyncUpdate.status == "applied", not_held_downgrade(),
    ).order_by(DeliverySyncUpdate.created_at.desc(), DeliverySyncUpdate.id.desc()).limit(1))


def _sorts_below(version, sent):
    """Whether ``version`` is older than ``sent``; None when ``sent`` is
    unknown. A version that is itself unknown can't be shown not to be older."""
    from packages.core.blueprints.registry import version_sort_key

    if not sent:
        return None
    return not version or version_sort_key(version) < version_sort_key(sent)


async def _supersede_newer(db, row, version):
    """A source that went back to ``version`` left its newer releases: the
    client's unsent snapshots of them never go out."""
    from packages.core.blueprints.registry import version_sort_key

    if not version:
        return
    unsent = (await db.scalars(select(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id == row.id, DeliverySyncUpdate.status.in_(_UNSENT),
        DeliverySyncUpdate.source_version.is_not(None), not_held_downgrade(),
    ).with_for_update())).all()
    for event in unsent:
        if version_sort_key(event.source_version) > version_sort_key(version):
            event.status, event.next_attempt_at = "superseded", None


def now():
    return datetime.now(timezone.utc)


def follows(row):
    policy = row.auto_sync or {}
    return bool(policy.get("enabled") and (
        row.phase in ("trial", "awaiting_acceptance") or policy.get("consented")
    ))


async def sync_views(db, deliveries):
    """Project queued source snapshots immediately, without locking customer rows.

    A held snapshot (the source is below what the client has) is never the
    pending one; while it is the newest, ``held_source_version`` names it."""
    views = {row.id: dict(row.auto_sync or {}) for row in deliveries}
    enabled = [row.id for row in deliveries if follows(row)]
    if not enabled:
        return views

    async def newest(condition):
        return {event.delivery_id: event for event in (await db.execute(select(
            DeliverySyncUpdate.delivery_id, DeliverySyncUpdate.status, DeliverySyncUpdate.created_at,
            DeliverySyncUpdate.id, DeliverySyncUpdate.source_version, DeliverySyncUpdate.delivery_version,
        ).where(DeliverySyncUpdate.delivery_id.in_(enabled), condition)
          .distinct(DeliverySyncUpdate.delivery_id)
          .order_by(DeliverySyncUpdate.delivery_id, DeliverySyncUpdate.created_at.desc(),
                    DeliverySyncUpdate.id.desc()))).all()}

    latest = await newest(not_held_downgrade())
    held = await newest(~not_held_downgrade())
    for delivery_id in enabled:
        event, kept = latest.get(delivery_id), held.get(delivery_id)
        if event is not None and event.status == "pending":
            views[delivery_id] = {**views[delivery_id], "state": "pending", "reason": None,
                                  "requirements": [], "source_version": event.source_version,
                                  "target_version": event.delivery_version}
        if kept is not None and (event is None or (kept.created_at, kept.id) > (event.created_at, event.id)):
            views[delivery_id] = {**views[delivery_id], "held_source_version": kept.source_version}
    return views


async def enqueue(db, row, payload, *, trigger_id, source_version=None, delivery_version=None, schedule=True):
    at = now()
    await db.execute(insert(DeliverySyncUpdate).values(
        id=generate_ulid(), delivery_id=row.id, trigger_id=trigger_id,
        payload=deepcopy(payload), source_version=source_version,
        source_fingerprint=blueprint_content_fingerprint(payload), delivery_version=delivery_version,
        status="pending" if schedule else "parked", attempts=0, created_at=at, next_attempt_at=at if schedule else None,
    ).on_conflict_do_nothing(constraint="uq_delivery_sync_trigger"))


async def capture_source_upgrade(db, workspace, trigger_id, *, downgrade=False):
    """Inside the successful upgrade transaction, using each delivery's content
    scope. Returns ``(queued, held)``: how many clients it goes to, and how many
    it would have gone to but is held from.

    Going back changes only the source (R11). A client's snapshot is held
    (kept, never sent) when this version is older than the release that
    client already holds (``version_sent``), or, when that is unknown, when
    the source went back (``downgrade``). Then, and whenever the source went
    back, the client's unsent snapshots of newer releases are superseded."""
    from packages.core.blueprints.exporter import ExportError
    from packages.core.services.client_delivery import export_source

    rows = (await db.scalars(select(ClientWorkspaceDelivery).where(
        ClientWorkspaceDelivery.source_workspace_id == workspace.id,
        ClientWorkspaceDelivery.entity_id == workspace.entity_id,
        ClientWorkspaceDelivery.status.in_(("pending", "delivered", "needs_setup")),
    ))).all()
    version = installed_blueprint_record(workspace.settings).get(BLUEPRINT_VERSION_KEY)
    queued = held = 0
    for row in rows:
        schedule = follows(row) or (row.status == "pending" and (row.auto_sync or {}).get("requested"))
        try:
            payload = await export_source(db, workspace, (row.content_release or {}).get("knowledge_document_ids") or [])
        except (ExportError, ValueError):
            # One invalid selection must not undo an otherwise valid source
            # upgrade. Persist a visible blocker, never export a later draft.
            payload = {"_sync_error": "source_export"}
        # Paused/manual relationships retain a source snapshot privately, with
        # no target write or dispatch. Resuming can catch up to the latest
        # committed configuration without exporting subsequent draft edits.
        below = _sorts_below(version, await version_sent(db, row))
        hold = downgrade if below is None else below
        if hold or downgrade:
            await _supersede_newer(db, row, version)
        if hold:
            await enqueue(db, row, payload, trigger_id=f"{DOWNGRADE_TRIGGER_PREFIX}{trigger_id}",
                          source_version=version, schedule=False)
            held += bool(schedule)
        else:
            await enqueue(db, row, payload, trigger_id=trigger_id, source_version=version, schedule=bool(schedule))
            queued += bool(schedule)
    return queued, held


async def pause_on_revert(db, workspace):
    """Stop following the provider after this Workspace went back. True when
    it was following, so the next provider update would have moved it again."""
    row = await db.scalar(select(ClientWorkspaceDelivery).where(
        ClientWorkspaceDelivery.target_workspace_id == workspace.id,
        ClientWorkspaceDelivery.target_entity_id == workspace.entity_id,
    ).with_for_update())
    if row is None:
        return False
    was_following = follows(row)
    row.auto_sync = {**(row.auto_sync or {}), "enabled": False, "state": "paused", "reason": "rollback"}
    await db.execute(update(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id == row.id, DeliverySyncUpdate.status.in_(OPEN),
    ).values(status="cancelled", next_attempt_at=None))
    return was_following


async def record_target_upgrade(db, workspace, revision, fully_synchronized):
    row = await db.scalar(select(ClientWorkspaceDelivery).where(
        ClientWorkspaceDelivery.target_workspace_id == workspace.id,
        ClientWorkspaceDelivery.target_entity_id == workspace.entity_id,
    ).with_for_update())
    if row is None:
        return
    if row.phase == "awaiting_acceptance":
        row.phase = "trial"
    row.acceptance = {**(row.acceptance or {}), "configuration_revision": revision}
    if follows(row):
        row.auto_sync = {
            **row.auto_sync, "state": "synced" if fully_synchronized else "needs_attention",
            "reason": None if fully_synchronized else "local_changes",
            "requirements": [],
            "applied_version": installed_blueprint_record(workspace.settings).get(BLUEPRINT_VERSION_KEY),
            "updated_at": now().isoformat(),
        }


async def _worker_actor(db, row, target):
    """Use an existing live provider grant. Never create access or impersonate the owner."""
    from packages.core.models.workspace_collaboration import WorkspaceCollaboration
    from packages.core.services.client_trial_access import access_for_phase
    from packages.core.services.external_collaboration_access import collaborator_workspace_ids
    from packages.core.services.workspace_collaboration import live_boundary
    from packages.core.services.workspace_access import lock_workspace_recipient_authorization, user_can_manage_workspace
    from packages.core.services.actor_authorization import AuthenticatedUserCredential, resolve_current_user_actor

    role = access_for_phase(row)
    if not role:
        raise HTTPException(403, "Provider maintenance access was removed")
    grants = (await db.scalars(select(WorkspaceCollaboration).where(
        WorkspaceCollaboration.delivery_id == row.id,
        WorkspaceCollaboration.workspace_id == target.id,
        WorkspaceCollaboration.entity_id == target.entity_id,
        WorkspaceCollaboration.role == role, WorkspaceCollaboration.status == "active",
    ).order_by(WorkspaceCollaboration.id))).all()
    for grant in grants:
        if not grant.user_id:
            continue
        await lock_workspace_recipient_authorization(
            db, workspace_id=target.id, entity_id=target.entity_id, user_id=grant.user_id,
        )
        await db.refresh(grant, with_for_update=True)
        try:
            await live_boundary(db, grant)
        except HTTPException:
            continue
        if target.id not in await collaborator_workspace_ids(db, user_id=grant.user_id, entity_id=target.entity_id):
            continue
        resolved = await resolve_current_user_actor(db, AuthenticatedUserCredential(
            user_id=grant.user_id, entity_id=target.entity_id, token_version=None,
        ))
        if resolved is None or not await user_can_manage_workspace(
            db, workspace_id=target.id, user_id=grant.user_id, entity_role=resolved.role,
        ):
            continue
        # A detached request-shaped identity: never change the persisted User's
        # primary company. Component writers recheck this actor's live access.
        token_version = await db.scalar(select(User.token_version).where(User.id == grant.user_id))
        return User(id=grant.user_id, entity_id=target.entity_id, role=resolved.role, token_version=token_version)
    raise HTTPException(403, "No live provider maintenance grant")


def _progress(row, event, state, reason=None, **extra):
    row.auto_sync = {
        **(row.auto_sync or {}), "state": state, "reason": reason,
        "requirements": [],
        "source_version": event.source_version, "source_fingerprint": event.source_fingerprint,
        "target_version": event.delivery_version, "attempts": event.attempts,
        "updated_at": now().isoformat(), **extra,
    }
    event.status = state
    event.next_attempt_at = None


async def process_delivery(db, delivery_id):
    """One transaction per customer. A crash rolls back both apply and receipt."""
    from packages.core.blueprints.recommended_upgrade import apply_recommended, UpgradeNeedsReview
    from packages.core.blueprints.registry import next_release_version, record_release
    from packages.core.blueprints.upgrade import BlueprintUpgradeAccessDeniedError, BlueprintUpgradeRehearsalFailedError
    from packages.core.services.client_delivery import content_version, delivery_blueprint_id, require_source
    from packages.core.services.reusable_resource_locks import lock_reusable_resource_lifecycle
    from packages.core.services.workspace_access import lock_workspace_access_boundary
    from packages.core.services.workspace_update_offer import UPDATE_CHOICE, close_update_cards
    from packages.core.services.actor_authorization import AuthenticatedUserCredential, resolve_current_user_actor

    row = await db.get(ClientWorkspaceDelivery, delivery_id)
    if row is None:
        await db.execute(update(DeliverySyncUpdate).where(DeliverySyncUpdate.delivery_id == delivery_id).values(
            status="cancelled", next_attempt_at=None,
        ))
        return
    # All source/target mutators use their lifecycle locks; serialize before
    # deciding on policy or freezing the exact pending release.
    await lock_workspace_access_boundary(db, workspace_id=row.source_workspace_id, entity_id=row.entity_id)
    await db.refresh(row)
    target = None
    if row.target_workspace_id:
        await lock_reusable_resource_lifecycle(db, entity_id=row.target_entity_id)
        target = await lock_workspace_access_boundary(
            db, workspace_id=row.target_workspace_id, entity_id=row.target_entity_id,
        )
    row = await db.scalar(select(ClientWorkspaceDelivery).where(
        ClientWorkspaceDelivery.id == delivery_id,
    ).with_for_update().execution_options(populate_existing=True))
    events = (await db.scalars(select(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id == delivery_id, DeliverySyncUpdate.status.in_(OPEN),
    ).order_by(DeliverySyncUpdate.created_at.desc(), DeliverySyncUpdate.id.desc()).with_for_update())).all()
    if not events:
        return
    event = events[0]
    if event.status in ("needs_attention", "failed") and event.next_attempt_at is None:
        return
    # v3 compares the installed baseline directly with any target release.
    # Coalesce only unstarted configurations, while holding the target lock.
    for older in events[1:]:
        older.status, older.next_attempt_at = "superseded", None
    pending_invite = row.status == "pending" and (row.auto_sync or {}).get("requested")
    if not follows(row) and not pending_invite:
        event.status, event.next_attempt_at = "cancelled", None
        return
    try:
        async with db.begin_nested():
            if row.status not in ("pending", "delivered", "needs_setup"):
                raise HTTPException(410, "Delivery is no longer available")
            await require_source(db, row)
            if await resolve_current_user_actor(db, AuthenticatedUserCredential(
                user_id=row.created_by, entity_id=row.entity_id, token_version=None,
            )) is None:
                raise HTTPException(403, "Source authority is no longer active")
            if pending_invite and row.expires_at <= now():
                raise HTTPException(410, "Invitation expired")
            actor = None
            if row.target_workspace_id:
                if target is None or target.deleted_at is not None:
                    raise HTTPException(410, "Customer Workspace is no longer available")
                if installed_blueprint_record(target.settings).get(BLUEPRINT_ID_KEY) != delivery_blueprint_id(row.id):
                    raise HTTPException(409, "Customer Workspace has another update source")
                actor = await _worker_actor(db, row, target)
            if event.payload.get("_sync_error"):
                raise UpgradeNeedsReview("source_export")
            if event.delivery_version is None:
                version = await next_release_version(
                    db, delivery_blueprint_id(row.id), event.payload, current_version=content_version(row),
                    stored_fingerprint=blueprint_content_fingerprint(row.payload),
                )
                await record_release(db, delivery_blueprint_id(row.id), event.payload, version,
                                     delivery=row, published_by=row.created_by)
                row.content_release = {**(row.content_release or {}), "version": version,
                                       SOURCE_VERSION_KEY: event.source_version,
                                       "published_at": now().isoformat(), "published_by": row.created_by}
                event.delivery_version = version
            result = None
            if target is not None:
                result = await apply_recommended(
                    db, workspace=target, source=event.payload, version=event.delivery_version,
                    source_id=delivery_blueprint_id(row.id), actor=actor, delivery_sync=True,
                    source_managed_trial=row.phase == "trial" and (row.auto_sync or {}).get("source_managed") is True,
                )
                await close_update_cards(db, entity_id=target.entity_id, workspace_id=target.id,
                                         user_id=actor.id, resolution={"choice": UPDATE_CHOICE,
                                         "payload": {"version": event.delivery_version}})
            customized = result is not None and not result["fully_synchronized"]
            _progress(row, event, "needs_attention" if customized else "synced",
                      "local_changes" if customized else None,
                      applied_version=event.delivery_version if target else None)
            # A retained local change is a completed application, not a job to
            # retry endlessly. A future release may reconcile it.
            event.status = "applied"
    except UpgradeNeedsReview as exc:
        await db.refresh(row)
        await db.refresh(event)
        _progress(row, event, "waiting" if exc.reason == "active_runs" else "needs_attention", exc.reason,
                  requirements=exc.requirements)
        if exc.reason == "active_runs":
            event.next_attempt_at = now() + timedelta(seconds=30)
    except (HTTPException, BlueprintUpgradeAccessDeniedError) as exc:
        await db.refresh(row)
        await db.refresh(event)
        _progress(row, event, "needs_attention", "authorization" if not isinstance(exc, HTTPException)
                  or exc.status_code in (401, 403, 404, 410) else "source_changed")
    except BlueprintUpgradeRehearsalFailedError as exc:
        # The release would break the customer's data or service: nothing was applied, a person looks.
        await db.refresh(row)
        await db.refresh(event)
        _progress(row, event, "needs_attention", "rehearsal_failed", rehearsal=exc.rehearsal)
    except ValueError:
        await db.refresh(row)
        await db.refresh(event)
        _progress(row, event, "needs_attention", "configuration")
    except Exception:
        logger.exception("Delivery auto-sync failed for %s", delivery_id)
        await db.refresh(row)
        await db.refresh(event)
        event.attempts += 1
        _progress(row, event, "failed" if event.attempts >= 5 else "retrying", "temporary_failure")
        if event.attempts < 5:
            event.next_attempt_at = now() + timedelta(seconds=min(1800, 30 * 2 ** event.attempts))
    if target is not None and target.deleted_at is None:
        await _notify_progress(db, row, event, target)


async def _notify_progress(db, row, event, target):
    """A committed in-app result with a useful destination, once per outcome."""
    from packages.core.i18n import t
    from packages.core.services.notification_service import create_notification_once
    from packages.core.services.workspace_creators import workspace_creator_users

    state = (row.auto_sync or {}).get("state")
    if state not in ("synced", "needs_attention", "failed"):
        return
    owner = (await workspace_creator_users(db, [target])).get(target.id)
    if owner is None or owner.deleted_at is not None or owner.status != "active":
        return
    locale = owner.locale or "en"
    await create_notification_once(
        db, target.entity_id, owner.id, "workspace_update_available",
        t("delivery_sync.synced" if state == "synced" else "delivery_sync.blocked", locale, workspace=target.name),
        body=t("delivery_sync.details", locale),
        link=f"/workspaces/{target.id}?tab=collaboration", workspace_id=target.id,
        idempotency_key=f"delivery-sync:{event.id}:{state}", push_realtime=False,
    )


async def set_policy(db, row, *, enabled, user_id, customer=False, source_managed=None):
    policy = row.auto_sync or {}
    if source_managed and (row.phase != "trial" or not enabled or not row.target_workspace_id):
        raise HTTPException(409, "Source-managed definitions require an installed trial with following enabled")
    if enabled and not customer and policy.get("paused_by_customer"):
        raise HTTPException(403, "Only the customer can resume updates they paused")
    if enabled and row.target_workspace_id and row.phase == "delivered" and not customer and not policy.get("consented"):
        raise HTTPException(409, "The customer must enable ongoing automatic updates once")
    if ((source_managed is None or bool(policy.get("source_managed")) == source_managed)
            and policy.get("enabled") == enabled and policy.get("state") in ("pending", "waiting", "retrying", "synced", "paused")
            and (not customer or (policy.get("consented") == enabled
                                  and policy.get("paused_by_customer") == (not enabled)))):
        return policy
    row.auto_sync = {**policy, "enabled": enabled, "requested": enabled,
                     **({"source_managed": source_managed} if source_managed is not None else {}),
                     "state": "pending" if enabled else "paused", "reason": None,
                     **({"consented": enabled, "consented_by": user_id,
                         "paused_by_customer": not enabled} if customer else {})}
    if not enabled:
        await db.execute(update(DeliverySyncUpdate).where(
            DeliverySyncUpdate.delivery_id == row.id, DeliverySyncUpdate.status.in_(OPEN),
        ).values(status="cancelled", next_attempt_at=None))
    else:
        # Retry the preserved snapshot on resumption; never re-export a draft,
        # and never send an older release the source went back to, or a newer
        # one it went back from.
        latest = await db.scalar(select(DeliverySyncUpdate).where(
            DeliverySyncUpdate.delivery_id == row.id, resumable(),
        ).order_by(DeliverySyncUpdate.created_at.desc(), DeliverySyncUpdate.id.desc()).limit(1))
        payload = latest.payload if latest else row.payload
        await enqueue(db, row, payload, trigger_id=generate_ulid(),
                      source_version=latest.source_version if latest else None,
                      delivery_version=latest.delivery_version if latest else (row.content_release or {}).get("version"))
    return row.auto_sync
