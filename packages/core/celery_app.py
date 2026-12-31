"""Manor AI Celery application — async task execution."""
from __future__ import annotations

import asyncio
import logging
import os
from urllib.parse import urlsplit, urlunsplit

from celery import Celery
from celery.schedules import crontab
from celery.signals import (
    after_setup_logger,
    after_setup_task_logger,
    worker_init,
    worker_process_init,
    worker_process_shutdown,
    worker_shutting_down,
)
from kombu import Queue

from packages.core.queues import CeleryQueue, route_task
from packages.core.worker_drain import mark_worker_draining, register_worker_main_process
from packages.core.observability.log_redaction import install_sensitive_log_filter

logger = logging.getLogger(__name__)

# How long Redis waits for an ack before redelivering a message. It must
# stay above every task's hard time limit (the longest is about 3h), so
# "visibility timeout > celery hard limit" cannot silently invert.
CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS = 7 * 60 * 60


@after_setup_logger.connect
@after_setup_task_logger.connect
def _install_worker_log_redaction(logger=None, **_kwargs) -> None:
    install_sensitive_log_filter(logger)

# The single-container preview supplies REDIS_URL but not separate Celery URLs.
# The fallback matches Settings.REDIS_URL: the local dev Redis on port 6389.
# Keep broker/results in separate Redis DBs even in that configuration.
def _redis_db_url(database: int) -> str:
    parts = urlsplit(os.getenv("REDIS_URL", "redis://localhost:6389/0"))
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL") or _redis_db_url(2)
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND") or _redis_db_url(3)
CELERY_RESULT_EXPIRES_SECONDS = int(os.getenv("CELERY_RESULT_EXPIRES_SECONDS", "3600"))

celery_app = Celery(
    "manor",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
)

# Configuration
celery_app.conf.update(
    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Time limits (seconds)
    task_soft_time_limit=300,
    task_time_limit=600,
    # Reliability
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Beat includes second-level maintenance tasks. Their AsyncResult values are
    # diagnostic only, so keeping Celery's default one-day retention can fill a
    # small Redis result backend before the next cleanup sweep.
    result_expires=CELERY_RESULT_EXPIRES_SECONDS,
    # ``task_acks_late`` only means "ack when the task finishes" — it is the
    # BROKER that decides how long it waits for that ack before handing the
    # message to somebody else. Redis has no server-side ack, so kombu emulates
    # one with ``visibility_timeout``, whose default is ONE HOUR: without this
    # setting every task still running at the 60-minute mark was re-delivered
    # to a second worker while the first was still executing it. See
    # CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS.
    broker_transport_options={
        "visibility_timeout": CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS,
    },
    # The result backend speaks the same Redis dialect and applies the same
    # default; keep them aligned so a long task's bookkeeping isn't reaped early.
    result_backend_transport_options={
        "visibility_timeout": CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS,
    },
    # Worker
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=100,
    # Child startup performs two best-effort 10s pricing-cache warmups.
    worker_proc_alive_timeout=30.0,
    # Queues — heavy work is separated from the control plane so concurrent long
    # tasks can no longer starve cleanup_expired_leases /
    # scheduler.tick. Versioned recovery is separate so a rolling-deploy worker
    # cannot consume a settlement wire contract it does not understand. Every
    # task's queue comes from the explicit registry in
    # packages/core/queues.py (a dotted-name lookup, never a prefix match); the
    # default queue keeps its historical name so a worker started without -Q
    # still consumes the whole control plane.
    # ``routing_key`` is pinned to the queue name on purpose: the Redis
    # transport resolves a direct-exchange message to the list named by the
    # routing key, and celery's default routing key is "celery" — leaving it
    # implicit would silently deliver every heavy task back into the control
    # plane's list.
    task_queues=tuple(
        Queue(queue.value, routing_key=queue.value) for queue in CeleryQueue
    ),
    task_default_queue=CeleryQueue.CONTROL.value,
    task_routes=(route_task,),
    # Timezone
    timezone="UTC",
    enable_utc=True,
)

# Register task modules explicitly (files are named *_tasks.py, not tasks.py,
# so autodiscover_tasks won't find them).
celery_app.conf.include = [
    "packages.core.tasks.ai_tasks",
    "packages.core.tasks.embedding_tasks",
    "packages.core.tasks.media_analysis_tasks",
    "packages.core.tasks.workspace_translation_tasks",
    "packages.core.tasks.workspace_cover_tasks",
    "packages.core.tasks.workspace_server_tasks",
    "packages.core.tasks.workspace_recommendation_tasks",
    "packages.core.tasks.monitor_tasks",
    "packages.core.tasks.scheduler_tasks",
    "packages.core.tasks.oauth_refresh",
    "packages.core.tasks.channel_tasks",
    "packages.core.tasks.metrics_tasks",
    "packages.core.tasks.deletion_tasks",
    "packages.core.tasks.event_tasks",
    "packages.core.tasks.maintenance_tasks",
    "packages.core.tasks.media_tasks",
    "packages.core.tasks.apify_tasks",
    "packages.core.tasks.runtime_tasks",
    "packages.core.tasks.room_agent_tasks",
    "packages.core.tasks.workspace_draft_tasks",
    "packages.core.tasks.delivery_tasks",
]

# Beat schedule — periodic jobs
celery_app.conf.beat_schedule = {
    "delivery-sync-sweep": {"task": "delivery.sync_sweep", "schedule": 30.0},
    # Uploaded media awaiting its description (lost dispatches, retries due,
    # accounts that topped up credit). Bounded batch; the work runs on HEAVY.
    "knowledge-media-analysis-sweep": {
        "task": "knowledge.sweep_media_analysis",
        "schedule": 300.0,
    },
    "room-agent-pending-recovery": {
        "task": "room_agent.recover_pending",
        "schedule": 15.0,
    },
    # Architect turns whose process died (a release restarted the pod) are
    # run again once their claim expires.
    "workspace-draft-turn-recovery": {
        "task": "workspace_draft.recover_turns",
        "schedule": 30.0,
    },
    "apify-collection-recovery": {
        "task": "apify.reconcile_collections",
        "schedule": 60.0,
    },
    "runtime-sandbox-scheduler": {
        "task": "runtime.sandbox_scheduler",
        "schedule": 2.0,
    },
    "runtime-outbox-dispatch": {
        "task": "runtime.outbox_dispatch",
        "schedule": 1.0,
    },
    "runtime-task-coordinator-recovery": {
        "task": "runtime.task_coordinator_recovery",
        "schedule": 10.0,
    },
    "scheduler-tick": {
        "task": "scheduler.tick",
        "schedule": 60.0,  # every 60 seconds
    },
    "scheduler-skill-generation-sweep": {
        "task": "scheduler.skill_generation_sweep",
        "schedule": 30.0,
    },
    "agent-claim-loss-recovery-sweep-v2": {
        "task": "agent.recover_claim_loss_sweep_v2",
        "schedule": 60.0,
    },
    "agent-initiative-delivery-sweep": {
        "task": "agent_initiative.delivery_sweep",
        "schedule": 60.0,
    },
    "workflow-resume-sweep": {
        "task": "workflow.resume_sweep",
        "schedule": 15.0,
    },
    "workflow-terminal-effect-sweep": {
        "task": "workflow.terminal_effect_sweep",
        "schedule": 15.0,
    },
    "workflow-purge-expired-captures": {
        # A heavy tick may wait behind long work; two hours on, a later tick does its work.
        "task": "workflow.purge_expired_captures",
        "schedule": 3600.0,
        "options": {"expires": 7200.0},
    },
    "workflow-expired-claim-recovery": {
        "task": "workflow.recover_expired_claims",
        "schedule": 60.0,
    },
    "workflow-unclaimed-dispatch-recovery": {
        "task": "workflow.redispatch_unclaimed_runs",
        "schedule": 60.0,
    },
    "media-reference-cleanup": {
        # Provider input snapshots (uploads/media-references/<job id>/), not
        # deliverables. Daily sweep, 30-day retention by default.
        "task": "media.cleanup_media_references",
        "schedule": crontab(hour=4, minute=30),
    },
    "media-display-variant-backfill": {
        # Files older than display variants, a small batch at a time until none are left.
        "task": "media.backfill_display_variants",
        "schedule": 300.0,
    },
    "ai-edit-session-cleanup": {
        # AI Edit sessions keep multi-turn context while their editor is open.
        # Explicit close deletes immediately; this sweep recovers crashed tabs.
        "task": "maintenance.cleanup_ai_edit_sessions",
        "schedule": 3600.0,
    },
    "oauth-dynamic-client-cleanup": {
        # Self-registered (RFC 7591) MCP clients that never finished a sign-in
        # or whose every session ended. MANOR_OAUTH_DYNAMIC_CLIENT_TTL_HOURS.
        "task": "maintenance.cleanup_oauth_dynamic_clients",
        "schedule": 3600.0,
    },
    "entity-chat-extraction-sweep": {
        # Entity-level (workspace-less) chats have no per-workspace
        # extraction job; this sweep gives the main assistant chat the
        # same memory pipeline. Bookmark-guarded, so quiet entities cost
        # one indexed query per pass.
        "task": "memory.entity_chat_extraction_sweep",
        "schedule": 6 * 3600.0,  # every 6h, matching workspace extraction
    },
    "memory-layer-migration": {
        # Earlier memory moves into the layer files a few entities at a time;
        # once every entity is marked complete it is one indexed query.
        "task": "memory.migrate_layers",
        "schedule": 1800.0,
    },
    "document-review-backfill": {
        # Past review decisions onto their files a few entities at a time;
        # once every entity is marked complete it is one indexed query.
        "task": "documents.backfill_reviews",
        "schedule": 1800.0,
    },
    "teams-subscription-renewal": {
        "task": "channel.ms_teams_subscription_tick",
        "schedule": 6 * 3600.0,
    },
    "outlook-subscription-renewal": {
        "task": "channel.outlook_subscription_tick",
        "schedule": 6 * 3600.0,
    },
    "hitl-waiting-reminder": {
        # Reminds the people a waiting card is for (24h, then once more).
        "task": "monitor.hitl_waiting_reminder",
        "schedule": 900.0,  # every 15 minutes
    },
    "sla-breach-check": {
        # Sweeps open tasks against their SLA policies, flips
        # ``sla_breached`` and fires the first escalation rule. Cheap
        # when no policies exist (joins filter out empties).
        "task": "monitor.sla_breach_check",
        "schedule": 600.0,  # every 10 minutes
    },
    "oauth-refresh": {
        "task": "oauth.refresh_tick",
        "schedule": 60.0,  # every minute — scans for tokens expiring <5 min
    },
    "notification-dispatch-due": {
        # Per-minute sweep for ``notify(deliver_at=…)`` scheduled rows.
        # Cheap when the queue is empty (indexed scan, exits in a few ms).
        "task": "notification.dispatch_due",
        "schedule": 60.0,
    },
    "external-event-delivery-due": {
        # EventLog owns the retry state, so business workers never have to wait
        # indefinitely for webhook/email/channel network calls.
        "task": "events.dispatch_external_due",
        "schedule": 60.0,
    },
    "integration-health-tick": {
        "task": "integrations.health_tick",
        "schedule": crontab(hour=4, minute=15),  # once daily at 04:15 UTC
    },
    "integrations-deliver-incident-notices": {
        "task": "integrations.deliver_incident_notices",
        "schedule": 300.0,
        # Set by hand (heavy queue, see ``_apply_beat_expiry``): a tick that
        # waited behind long work is worthless once its successor is due,
        # because every tick picks up all un-notified incidents. Dropping it
        # keeps a backlog from replaying overlapping deliveries; the
        # per-incident idempotency key covers any overlap that remains.
        "options": {"expires": 240.0},
    },
    # Each tick sends the digest to people between 09:00 and noon local who have not had it today, so a dropped tick is caught up by the next.
    "workspace-digest-sweep": {
        "task": "workspace.digest_sweep",
        "schedule": 900.0,
        "options": {"expires": 600.0},
    },
    "workspace-attention-sweep": {
        # Watch layer: keep attention items in step with platform state.
        "task": "workspace.attention_sweep",
        "schedule": 300.0,
        "options": {"expires": 240.0},
    },
    "automation-platform-recovery": {
        # Technical failures are recovered here, without asking anyone.
        "task": "automation.platform_recovery",
        "schedule": 300.0,
        "options": {"expires": 240.0},
    },
    "automation-stale-work-sweep": {
        # Close work nothing will move again (30 days quiet) and expire old asks.
        "task": "automation.stale_work_sweep",
        "schedule": 3600.0,
        "options": {"expires": 3000.0},
    },
    "sync-openrouter-pricing": {
        # Keep runtime pricing aligned with OpenRouter changes.
        # Override cadence with OPENROUTER_PRICING_SYNC_SECONDS.
        "task": "maintenance.sync_openrouter_pricing",
        "schedule": float(os.getenv("OPENROUTER_PRICING_SYNC_SECONDS", "43200")),
    },
    # M3 Worker / Dispatcher layer
    "cleanup-expired-leases": {
        "task": "packages.core.tasks.ai_tasks.cleanup_expired_leases",
        "schedule": 30.0,  # every 30s — leases default to 5min TTL
    },
    "workspace-readiness-check": {
        # Lightweight DB-only check: did any workspace become unblocked?
        # If so, triggers a Strategist review immediately.
        "task": "monitor.workspace_readiness_check",
        "schedule": 600.0,  # every 10 minutes
    },
    "experiment-guardrail-tick": {
        # M13: stop running experiments on consecutive cohort failures /
        # max_runs / expiry, remove their overlay, auto-evaluate. Pure DB
        # arithmetic — cheap no-op when no experiment is running.
        "task": "experiments.guardrail_tick",
        "schedule": 300.0,  # every 5 minutes
    },
    "budget-monthly-reset": {
        # Daily — first-of-month catches the calendar rollover, runs
        # on other days are cheap no-ops. Pairs with billing-cycle-check
        # above (different scope: per-workspace caps vs entity AI budgets).
        "task": "packages.core.tasks.ai_tasks.budget_monthly_reset",
        "schedule": crontab(hour=0, minute=5),
    },
    "metrics-daily-rollup": {
        # Runs 15 minutes after midnight UTC so the prior day's data is
        # fully written (no in-flight requests still landing rows dated
        # "yesterday" at the stroke of midnight).
        "task": "metrics.daily_rollup",
        "schedule": crontab(hour=0, minute=15),
    },
    "metrics-workspace-health-refresh": {
        # Hourly at :20 — after the 00:15 daily roll-up has finished on the
        # midnight hour, and off the top of the hour where most jobs fire.
        "task": "metrics.workspace_health_refresh",
        "schedule": crontab(minute=20),
    },
    "metrics-http-flush": {
        # Snapshot-sync the Redis HTTP traffic counters into
        # http_request_hourly (reads the last few hour buckets;
        # absolute-set upsert, so re-runs converge instead of
        # double-counting).
        "task": "metrics.http_flush",
        "schedule": 300.0,  # every 5 minutes
    },
    "ops-purge-soft-deleted-workspaces": {
        # Daily 02:00 UTC — hard-deletes workspaces past the soft-delete
        # grace window. Override grace via WORKSPACE_PURGE_GRACE_DAYS env.
        "task": "ops.purge_soft_deleted_workspaces",
        "schedule": crontab(hour=2, minute=0),
    },
    "ops-purge-soft-deleted-users": {
        # Daily 02:15 UTC — hard-deletes user accounts past the
        # soft-delete grace window (and cascade-deletes the entity if
        # the user was the entity's sole admin).
        "task": "ops.purge_soft_deleted_users",
        "schedule": crontab(hour=2, minute=15),
    },
    "maintenance-runtime-file-recovery": {
        "task": "maintenance.recover_runtime_file_commits",
        "schedule": 60.0,
    },
    "maintenance-settle-staged-approval-outputs": {
        # Files a run made while its approval was pending: kept once the
        # approval is spent, deleted once it is refused or abandoned.
        "task": "maintenance.settle_staged_approval_outputs",
        "schedule": 600.0,
    },
    "maintenance-sweep-approval-blobs": {
        # Large attachment bytes held outside an approval's frozen call:
        # deleted once no pending or granted approval names them.
        "task": "maintenance.sweep_approval_blobs",
        "schedule": 3600.0,
    },
    "maintenance-cleanup-chat-uploads": {
        # Daily 03:05 UTC - removes expired hidden chat attachments from
        # uploads/chat. Knowledge files and generated artifacts are excluded.
        "task": "maintenance.cleanup_chat_uploads",
        "schedule": crontab(hour=3, minute=5),
    },
    "maintenance-cleanup-knowledge-temp": {
        # Daily 03:25 UTC - removes expired files from Knowledge scratch
        # directories (tmp/, temp/, sandbox output). Files a Document row
        # points at are kept.
        "task": "maintenance.cleanup_knowledge_temp",
        "schedule": crontab(hour=3, minute=25),
    },
    "maintenance-cleanup-work-artifacts": {
        # Daily 03:35 UTC - permanently deletes expired work files that media
        # tools registered in Knowledge and that nothing refers to any more.
        "task": "maintenance.cleanup_work_artifacts",
        "schedule": crontab(hour=3, minute=35),
    },
    "maintenance-cleanup-document-upload-recovery": {
        # Daily 03:15 UTC - removes expired browser-upload recovery markers
        # and only the source bytes that still have no Document projection.
        "task": "maintenance.cleanup_document_upload_recovery",
        "schedule": crontab(hour=3, minute=15),
    },
    "maintenance-repair-missing-document-files": {
        # Periodic DB <-> filesystem consistency scan. Missing generated media
        # is restored from provider source URLs when available. Missing files
        # are recorded in file_integrity; vector_status is not changed unless
        # DOCUMENT_FILE_REPAIR_MARK_FAILED=true.
        "task": "maintenance.repair_missing_document_files",
        "schedule": float(os.getenv("DOCUMENT_FILE_REPAIR_SECONDS", "1800")),
    },
    "media-recover-stale-jobs": {
        # Every minute - resumes provider polling for video jobs stranded by
        # API reloads/worker exits and eventually marks them completed/failed.
        "task": "media.recover_stale_jobs",
        "schedule": 60.0,
    },
}

# Short-interval ticks are worthless once their successor is due: a worker
# that was down for a minute would otherwise replay ~30 sandbox-scheduler and
# ~60 outbox ticks back to back and delay the live ones by that much (seen
# after a worker restart: the sandbox scheduler claimed a ticket ~100 s late).
# Every interval entry up to this bound expires when the next tick is due.
BEAT_EXPIRE_MAX_INTERVAL_SECONDS = 60.0


def beat_interval_seconds(schedule_value) -> float | None:
    """Seconds for an interval schedule (number or timedelta); None for crontab."""
    from datetime import timedelta

    if isinstance(schedule_value, bool):
        return None
    if isinstance(schedule_value, (int, float)):
        return float(schedule_value)
    if isinstance(schedule_value, timedelta):
        return schedule_value.total_seconds()
    return None


def _apply_beat_expiry(schedule: dict) -> None:
    """Expire short control-plane and monitoring ticks when their successor is due.

    Only control- and ops-queue tasks qualify: the premise "the next tick
    supersedes this one" holds there because those workers keep up and the
    ops snapshot is single-flight anyway. On the heavy and recovery queues a
    tick may legitimately wait minutes behind long work; expiring it would
    drop the sweep exactly when it is needed (a stranded-job recovery sweep
    sharing the queue with the jobs it rescues).
    """
    from packages.core.queues import TASK_QUEUES, UNDECLARED_TASK_QUEUE, CeleryQueue

    expiring_queues = {CeleryQueue.CONTROL}
    for entry in schedule.values():
        interval = beat_interval_seconds(entry.get("schedule"))
        if interval is None:
            continue
        if interval <= 0 or interval > BEAT_EXPIRE_MAX_INTERVAL_SECONDS:
            continue
        queue = TASK_QUEUES.get(str(entry.get("task") or ""), UNDECLARED_TASK_QUEUE)
        if queue not in expiring_queues:
            continue
        options = entry.setdefault("options", {})
        options.setdefault("expires", float(interval))


_apply_beat_expiry(celery_app.conf.beat_schedule)


# ── JWT secret gate — same policy as API startup ──────────────────────
# Workers HMAC-sign Workflow approval continuations with JWT_SECRET_KEY and
# the API verifies them; a worker on a placeholder secret strands every
# approval. Runs once in the main worker process, before the pool forks.

@worker_init.connect
def _enforce_jwt_secret(**_kwargs: object) -> None:
    from packages.core.config import enforce_jwt_secret_policy, get_settings

    try:
        enforce_jwt_secret_policy(get_settings(), logger)
    except RuntimeError as exc:
        # Celery logs and swallows Exception from signal receivers, so only
        # SystemExit actually stops the worker from booting.
        raise SystemExit(str(exc)) from exc


# ── Shutdown drain ────────────────────────────────────────────────────
# A warm shutdown lets the running task continue until the pod's grace runs
# out. Long tasks (a Workflow run driving node after node) check this flag and
# hand the remainder to another worker at their next safe boundary. The flag
# is created before the pool forks so every child shares it.

@worker_init.connect
def _register_worker_drain(**_kwargs: object) -> None:
    register_worker_main_process()


@worker_shutting_down.connect
def _mark_worker_draining(**_kwargs: object) -> None:
    mark_worker_draining()


# ── OTEL tracing — opt-in (OTEL_ENABLED=true) ─────────────────────────
# Initialised per-process so each forked worker has its own tracer +
# OTLP exporter. shutdown_tracing flushes pending spans on exit.

@worker_process_init.connect
def _init_otel(**_kwargs: object) -> None:
    try:
        from packages.core.observability import init_tracing
        from packages.core.service_role import otel_service_name_for_role

        init_tracing(service_name=otel_service_name_for_role())
    except Exception:
        # Never block worker boot on tracing — log via celery's own
        # logger handle on the next step instead.
        pass

    try:
        from packages.core.services.openrouter_pricing_sync import (
            sync_openrouter_pricing_cache,
        )

        asyncio.run(sync_openrouter_pricing_cache(timeout_s=10.0))
    except Exception:
        pass



@worker_process_init.connect
def _warm_tool_registry(**_kwargs: object) -> None:
    # Registering ~1k built-in and MCP catalog tools is synchronous and takes
    # seconds. Done lazily it blocks the event loop of the first chat turn each
    # child process runs (after every deploy and child recycle).
    try:
        from packages.core.ai.runtime.tool_registry import (
            runtime_ensure_tool_registry_initialized,
        )

        runtime_ensure_tool_registry_initialized()
    except Exception:
        logger.warning("Tool registry warm-up failed; it will load on first use", exc_info=True)


@worker_process_shutdown.connect
def _shutdown_otel(**_kwargs: object) -> None:
    try:
        from packages.core.observability import shutdown_tracing
        shutdown_tracing()
    except Exception:
        pass
