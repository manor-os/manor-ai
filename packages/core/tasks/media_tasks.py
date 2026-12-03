"""Background tasks for async media generation (video, image)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import mimetypes
import os
import shutil
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import quote, unquote, urlsplit
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from packages.core.services.file_refs import parse_file_reference
from packages.core.services.generated_file_refs import entity_fs_open_url
from packages.core.services.workspace_layout import WorkspaceArtifactDir, project_production_root
from packages.core.tasks import video_adapters
from packages.core.services.platform_model_relays import active_model_relay, active_relay_http_options, relay_http_options
from packages.core.constants.media import (
    MEDIA_JOB_TERMINAL_STATUSES,
    MediaJobStatus,
    coerce_provider_media_status,
)

try:
    from packages.core.celery_app import celery_app
    from packages.core.tasks._runtime import run_in_worker as _run_async
except ModuleNotFoundError as exc:  # pragma: no cover - local lightweight test env
    if exc.name != "celery":
        raise

    class _NoopCelery:
        def task(self, *args, **kwargs):
            def _decorator(fn):
                def _delay(*_args, **_kwargs):
                    raise RuntimeError("Celery is not installed")
                fn.delay = _delay
                return fn
            return _decorator

    celery_app = _NoopCelery()

    def _run_async(coro):
        return asyncio.run(coro)

logger = logging.getLogger(__name__)


MEDIA_API_TIMEOUT = httpx.Timeout(connect=30.0, read=300.0, write=180.0, pool=30.0)
MEDIA_JOB_STALE_SECONDS = int(os.getenv("MEDIA_JOB_STALE_SECONDS", "120"))
MEDIA_JOB_MAX_PROCESSING_SECONDS = int(os.getenv("MEDIA_JOB_MAX_PROCESSING_SECONDS", "1800"))
MEDIA_JOB_ORPHAN_GRACE_SECONDS = int(os.getenv("MEDIA_JOB_ORPHAN_GRACE_SECONDS", "600"))
# One delivery of media.process_video_job owns a job at a time. Longer than the
# task's own time limit, so a live worker never loses its lease mid-poll.
VIDEO_WORKER_LEASE_SECONDS = int(os.getenv("VIDEO_WORKER_LEASE_SECONDS", "1260"))
VIDEO_DURATION_DEFAULT_SECONDS = 5
VIDEO_DURATION_MIN_SECONDS = 4
VIDEO_DURATION_MAX_SECONDS = 15
VIDEO_REFERENCE_MAX_SECONDS = 15.0
VIDEO_REFERENCE_TRIM_SECONDS = 14.9
VIDEO_REFERENCE_EXTENSIONS = {".mp4", ".mov", ".webm"}
VIDEO_RESOLUTION_DEFAULT = "720p"
VIDEO_RESOLUTION_CHOICES = ("480p", "720p", "1080p")
SEEDANCE_FAST_RESOLUTION_CHOICES = ("480p", "720p")
OPENROUTER_API_BASE_URL = "https://openrouter.ai/api/v1"
COMPLETED_WITHOUT_VIDEO_URL_ERROR = "Provider reported completion but did not return a video URL"
MEDIA_REFERENCE_URL_EXPIRES_SECONDS = int(os.getenv("MEDIA_REFERENCE_URL_EXPIRES_SECONDS", str(6 * 60 * 60)))
#: Input snapshots under uploads/media-references/<job id>/ are copies of
#: what was submitted to the provider, not deliverables. They are kept long
#: enough to explain and re-run a generation, then reclaimed.
MEDIA_REFERENCE_RETENTION_DAYS = int(os.getenv("MEDIA_REFERENCE_RETENTION_DAYS", "30"))
MEDIA_REFERENCE_URL_PREFLIGHT_ENABLED = os.getenv(
    "MEDIA_REFERENCE_URL_PREFLIGHT_ENABLED", "true"
).strip().lower() not in {"0", "false", "no", "off"}
MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS = float(os.getenv("MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS", "10"))
MEDIA_REFERENCE_URL_PREFLIGHT_ATTEMPTS = max(
    1,
    int(os.getenv("MEDIA_REFERENCE_URL_PREFLIGHT_ATTEMPTS", "4")),
)
MEDIA_REFERENCE_URL_PREFLIGHT_RETRY_DELAY_SECONDS = max(
    0.0,
    float(os.getenv("MEDIA_REFERENCE_URL_PREFLIGHT_RETRY_DELAY_SECONDS", "1")),
)
_MEDIA_REFERENCE_URL_TRANSIENT_STATUSES = {408, 425, 429, 500, 502, 503, 504}
# A refused video submit (rate limit, provider unavailable) is retried in the
# worker with backoff (5s, 15s by default), then the job waits as pending for
# the recovery sweep, which resubmits it each minute. It fails only once the
# provider has refused it for the whole window.
VIDEO_SUBMIT_ATTEMPTS = max(1, int(os.getenv("VIDEO_SUBMIT_ATTEMPTS", "3")))
VIDEO_SUBMIT_RETRY_DELAY_SECONDS = max(0.0, float(os.getenv("VIDEO_SUBMIT_RETRY_DELAY_SECONDS", "5")))
VIDEO_SUBMIT_REFUSAL_WINDOW_SECONDS = max(0, int(os.getenv("VIDEO_SUBMIT_REFUSAL_WINDOW_SECONDS", "900")))
# A relay may acknowledge a video before its poll endpoint can find the task.
# Retrying these GETs preserves the submitted job; never repeat the paid POST.
_XAI_POLL_PENDING_HTTP_STATUSES = {404, 408, 425, 429, 500, 502, 503, 504}


class ProviderPollTimeout(TimeoutError):
    """Provider job is still pending after this worker's active poll window."""


def parse_video_duration(value: Any) -> int | None:
    """Best-effort parse of user/tool duration values into whole seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        for suffix in ("seconds", "second", "secs", "sec", "s"):
            if text.endswith(suffix):
                text = text[: -len(suffix)].strip()
                break
        value = text
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def normalize_video_duration(value: Any, model: str | None = None) -> int:
    """Clamp duration to the provider-supported short-video range.

    The floor is the model's own declared minimum when its catalog entry has
    one (Gemini Omni makes 3 s clips), else the conservative tool floor.
    """
    from packages.core.constants.models import video_model_min_duration

    duration = parse_video_duration(value)
    if duration is None:
        duration = VIDEO_DURATION_DEFAULT_SECONDS
    max_seconds = 30 if model == "bytedance/seedance-2.5" else VIDEO_DURATION_MAX_SECONDS
    min_seconds = (video_model_min_duration(model) if model else None) or VIDEO_DURATION_MIN_SECONDS
    return min(max(duration, min_seconds), max_seconds)


def normalize_video_resolution(model: str | None, value: Any) -> str:
    """Normalize video resolution and clamp known provider/model limits."""
    raw = str(value or VIDEO_RESOLUTION_DEFAULT).strip().lower()
    aliases = {
        "480": "480p",
        "480p": "480p",
        "720": "720p",
        "720p": "720p",
        "1080": "1080p",
        "1080p": "1080p",
    }
    resolution = aliases.get(raw, VIDEO_RESOLUTION_DEFAULT)

    model_id = str(model or "").lower()
    if "seedance-2.0-fast" in model_id or "seedance-2-0-fast" in model_id:
        if resolution not in SEEDANCE_FAST_RESOLUTION_CHOICES:
            return VIDEO_RESOLUTION_DEFAULT
    if model:
        from packages.core.constants.models import video_model_capabilities

        declared = [str(r) for r in (video_model_capabilities(model).get("resolutions") or [])]
        if declared and resolution not in declared:
            # The closest declared resolution at or below the request, else the lowest one.
            order = ["480p", "720p", "1080p"]
            known = [r for r in order if r in declared]
            below = [r for r in known if order.index(r) <= order.index(resolution)]
            return (below[-1] if below else known[0]) if known else resolution
    return resolution


def _provider_exception_message(exc: Exception) -> str:
    """Return a user/debug-friendly error for provider exceptions.

    Some httpx timeout exceptions stringify to an empty string, which made
    media_jobs.error blank and left the UI with only "Video failed".
    """
    if isinstance(exc, httpx.WriteTimeout):
        return "Provider request write timed out while uploading prompt/reference images."
    if isinstance(exc, httpx.ReadTimeout):
        return "Provider request timed out while waiting for a response."
    if isinstance(exc, httpx.ConnectTimeout):
        return "Provider connection timed out."
    if isinstance(exc, httpx.TimeoutException):
        return f"Provider request timed out ({exc.__class__.__name__})."
    message = str(exc).strip()
    return message or exc.__class__.__name__


# ── Public entry points ──────────────────────────────────────────────────────


async def process_video_job(job_id: str) -> None:
    """Execute a video generation job in the background.

    1. Marks job as processing
    2. Calls OpenRouter video API
    3. Downloads result, saves to entity FS, registers as document
    4. Updates job status
    5. Pushes real-time notification (both success AND failure)
    """
    from packages.core.services.room_generated_files import room_media_job_approved_for_execution

    if not await room_media_job_approved_for_execution(job_id):
        return
    ok = await _mark_video_job_processing(job_id)
    if not ok:
        return

    # Run generation (long-running, outside DB session)
    try:
        result = await _call_video_api(job_id)
    except ProviderPollTimeout as exc:
        logger.info(
            "Video job %s is still pending after active poll window: %s. "
            "Leaving it processing for recovery polling.",
            job_id,
            exc,
        )
        # Hand the job to recovery polling right away.
        await _release_media_worker_lease(job_id)
        return
    except Exception as exc:
        error_message = _provider_exception_message(exc)
        logger.error("Video job %s failed: %s", job_id, error_message, exc_info=True)
        result = {"error": error_message}

    if result.get("submit_refused") and await _defer_refused_video_submit(job_id, str(result.get("error") or "")):
        return
    result.pop("submit_refused", None)
    await _finalize_video_job(job_id, result)


async def _defer_refused_video_submit(job_id: str, message: str) -> bool:
    """Return a job the provider refused to pending, within its refusal window.

    The provider accepted nothing, so the recovery sweep may submit it again.
    Returns False once the window is spent; the job then fails with the
    provider's last refusal.
    """
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import select

    now = datetime.now(timezone.utc)
    async with async_session() as db:
        job = (await db.execute(
            select(MediaJob).where(MediaJob.id == job_id).with_for_update()
        )).scalar_one_or_none()
        if not job or job.status in MEDIA_JOB_TERMINAL_STATUSES:
            return False
        params = dict(job.params or {})
        try:
            since = datetime.fromisoformat(str(params.get("submit_refused_since")))
        except ValueError:
            since = now
        if (now - since).total_seconds() >= VIDEO_SUBMIT_REFUSAL_WINDOW_SECONDS:
            return False
        params["submit_refused_since"] = since.isoformat()
        params["submit_refusals"] = int(params.get("submit_refusals") or 0) + 1
        params["last_submit_refusal"] = message[:300]
        params.pop("worker_lease_at", None)
        job.params = params
        job.status = MediaJobStatus.PENDING.value
        await db.commit()
    logger.warning("Video job %s submit refused; waiting for the recovery sweep: %s", job_id, message)
    return True


@celery_app.task(
    name="media.process_video_job",
    max_retries=0,
    soft_time_limit=900,
    time_limit=1200,
)
def process_video_job_task(job_id: str) -> dict:
    """Run a video job in the Celery worker instead of the API process."""
    try:
        _run_async(process_video_job(job_id))
        return {"ok": True, "job_id": job_id}
    except Exception as exc:  # noqa: BLE001
        logger.exception("media.process_video_job crashed for %s: %s", job_id, exc)
        try:
            _run_async(_finalize_video_job(job_id, {"error": _provider_exception_message(exc)}))
        except Exception:
            logger.exception("Failed to mark crashed video job %s as failed", job_id)
        return {"ok": False, "job_id": job_id, "error": _provider_exception_message(exc)}


@celery_app.task(
    name="media.generate_display_variants",
    max_retries=0,
    soft_time_limit=240,
    time_limit=300,
)
def generate_display_variants_task(document_id: str) -> dict:
    """Write and record a Document's versioned ``thumb`` for the manor-media origin."""
    from packages.core.services.media_variants import generate_display_variants

    try:
        status = _run_async(generate_display_variants(document_id))
    except Exception as exc:  # noqa: BLE001 - /thumbnail re-dispatches a lost run
        logger.exception("media.generate_display_variants failed for %s", document_id)
        return {"ok": False, "document_id": document_id, "error": str(exc)[:240]}
    return {"ok": True, "document_id": document_id, "status": status}


@celery_app.task(
    name="media.backfill_display_variants",
    max_retries=0,
    soft_time_limit=60,
    time_limit=90,
)
def backfill_display_variants_task() -> dict:
    """Queue ``thumb`` runs for a few Documents written before display variants existed."""
    from packages.core.services.media_variants import backfill_display_variants

    return {"ok": True, "dispatched": _run_async(backfill_display_variants())}


@celery_app.task(
    name="media.cleanup_media_references",
    max_retries=0,
    soft_time_limit=900,
    time_limit=1200,
)
def cleanup_media_references_task() -> dict:
    """Reclaim provider input snapshots older than the retention window.

    ``uploads/media-references/<job id>/`` holds copies of the images handed
    to the generation provider — inputs, not output. Deliverables live under
    the workspace's task archive and are never touched here.
    """
    from packages.core.services.entity_fs import get_entity_root, is_fs_enabled

    if not is_fs_enabled():
        return {"skipped": True, "reason": "fs_disabled"}

    cutoff = time.time() - MEDIA_REFERENCE_RETENTION_DAYS * 86400
    removed = 0
    reclaimed_bytes = 0
    scanned = 0

    async def _entity_ids() -> list[str]:
        from sqlalchemy import text as sql_text

        from packages.core.database import create_worker_session
        async with create_worker_session()() as db:
            rows = await db.execute(sql_text("SELECT id FROM entities"))
            return [row[0] for row in rows.all()]

    for entity_id in _run_async(_entity_ids()):
        try:
            root = os.path.join(get_entity_root(entity_id), "uploads", "media-references")
        except Exception:
            continue
        if not os.path.isdir(root):
            continue
        for job_dir in os.listdir(root):
            abs_dir = os.path.join(root, job_dir)
            if not os.path.isdir(abs_dir):
                continue
            scanned += 1
            try:
                if os.path.getmtime(abs_dir) >= cutoff:
                    continue
                size = sum(
                    os.path.getsize(os.path.join(dirpath, name))
                    for dirpath, _dirs, names in os.walk(abs_dir)
                    for name in names
                )
                shutil.rmtree(abs_dir)
            except OSError:
                logger.warning("media reference cleanup skipped %s", abs_dir, exc_info=True)
                continue
            removed += 1
            reclaimed_bytes += size

    logger.info(
        "media reference cleanup: scanned=%d removed=%d reclaimed=%.1fMB (retention %dd)",
        scanned, removed, reclaimed_bytes / 1_048_576, MEDIA_REFERENCE_RETENTION_DAYS,
    )
    return {
        "scanned": scanned,
        "removed": removed,
        "reclaimed_bytes": reclaimed_bytes,
        "retention_days": MEDIA_REFERENCE_RETENTION_DAYS,
    }


@celery_app.task(
    name="media.recover_stale_jobs",
    max_retries=0,
    soft_time_limit=240,
    time_limit=300,
)
def recover_stale_jobs_task() -> dict:
    """Recover async media jobs stranded by reloads, crashes, or lost polls."""
    try:
        async def _recover_all() -> dict:
            from packages.core.services.room_generated_files import reconcile_completed_room_media_jobs

            return {
                "ok": True,
                "video": await recover_stale_video_jobs(),
                "room_files": await reconcile_completed_room_media_jobs(),
            }

        return _run_async(_recover_all())
    except Exception as exc:  # noqa: BLE001
        logger.exception("media.recover_stale_jobs failed: %s", exc)
        return {"ok": False, "error": _provider_exception_message(exc)}


# Strong references to background tasks to prevent GC (Python 3.12+)
_background_tasks: set = set()


async def drain_media_background_tasks() -> None:
    """Finish inline heavy-worker children before their per-task loop closes.

    Agent waits normally keep this loop alive, but a Workflow tool node can
    return its pending receipt immediately. Teardown must not cancel a paid
    submission before its provider state or final Knowledge output is saved.
    Only children belonging to this loop are owned by this invocation.
    """
    loop = asyncio.get_running_loop()
    while tasks := [task for task in _background_tasks
                    if task.get_loop() is loop and not task.done()]:
        await asyncio.gather(*tasks, return_exceptions=True)


def _media_jobs_detached() -> bool:
    from packages.core.ai.runtime.media_job_scope import runtime_media_jobs_detached

    return runtime_media_jobs_detached() is not None


def _leave_pending_for_sweeper(label: str, job_id: str) -> None:
    """A parking host's job is never run on its loop (drained while parked)
    or a daemon thread; it stays PENDING and media.recover_stale_jobs
    dispatches it again once the broker is back."""
    logger.warning(
        "Celery dispatch failed for %s job %s; left pending for the stale-job sweeper",
        label, job_id, exc_info=True,
    )


def schedule_video_job(job_id: str) -> None:
    """Schedule a video job for background processing.

    Prefer Celery so provider polling survives API reloads. A heavy worker must
    run the child in its current loop: video tasks share the heavy queue, and a
    Workflow waiting for its own queued child would otherwise deadlock when the
    worker concurrency is one. A host that parks instead of waiting (the Task
    agent loop) always dispatches through Celery: run_in_worker would drain an
    in-loop job after the host parks, holding the heavy worker.
    """
    async def _run():
        try:
            await process_video_job(job_id)
        except Exception:
            logger.error("Video job %s crashed", job_id, exc_info=True)

    def _schedule_in_current_loop() -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        task = loop.create_task(_run())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return True

    detached = _media_jobs_detached()
    if (
        not detached
        and os.getenv("MANOR_SERVICE_ROLE", "").strip().lower() == "worker-heavy"
        and _schedule_in_current_loop()
    ):
        return

    try:
        process_video_job_task.delay(job_id)
        return
    except Exception:
        if detached:
            _leave_pending_for_sweeper("video", job_id)
            return
        logger.warning("Celery dispatch failed for video job %s; falling back in-process", job_id, exc_info=True)

    if _schedule_in_current_loop():
        return

    import threading
    threading.Thread(target=lambda: asyncio.run(_run()), daemon=True).start()


# ── Internal helpers ─────────────────────────────────────────────────────────


async def _release_media_worker_lease(job_id: str) -> None:
    """Let the next delivery claim a job this worker stopped processing."""
    from sqlalchemy import select

    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob

    async with async_session() as db:
        job = (await db.execute(
            select(MediaJob).where(MediaJob.id == job_id).with_for_update()
        )).scalar_one_or_none()
        if not job or job.status in MEDIA_JOB_TERMINAL_STATUSES:
            return
        params = dict(job.params or {})
        params.pop("worker_lease_at", None)
        job.params = params
        await db.commit()


async def _wake_parked_task(db, job) -> None:
    """Wake a Task agent loop parked on this job, in the job's own transaction.

    A savepoint keeps a failed wake from voiding the job's terminal state; the
    Task recovery sweep is the backstop for a wake that was not staged.
    """
    from packages.core.services.task_coordinator_wakeup import wake_task_coordinator_for_media_job

    if not (job.params or {}).get("task_id"):
        return
    try:
        async with db.begin_nested():
            await wake_task_coordinator_for_media_job(db, job)
    except Exception:
        logger.warning("Media job %s could not wake its parked Task", job.id, exc_info=True)


def _job_key_scope(job):
    """Resolve a media job's keys and models as the run that started it did.

    The tool picked them under its run's billing context: during a client
    delivery trial, the provider's. The worker runs outside that context, so
    it binds one for the job's Workspace and pinned payer, which the model
    resolver reads.
    """
    from packages.core.ai.runtime import runtime_llm_billing_context

    params = job.params or {}
    return runtime_llm_billing_context(
        job.entity_id,
        user_id=job.user_id,
        workspace_id=str(params.get("workspace_id") or "") or None,
        payer_entity_id=str(params.get("payer_entity_id") or "") or None,
        task_id=_video_task_id(job),
    )


async def _media_job_payer(db, job) -> str | None:
    """The entity a media job's charge goes to: the one its credits are held against.

    The payer is pinned when the job is reserved (a trial's provider pays for
    a job started during the trial even if it finishes after delivery).
    ``params.payer_entity_id`` keeps that pin when the reservation row is
    gone; with neither, the ledger resolves the Workspace's current payer.
    """
    from packages.core.services.credit_reservations import reservation_payer_by_source

    payer = await reservation_payer_by_source(db, source_kind="media_job", source_id=job.id)
    return payer or str((job.params or {}).get("payer_entity_id") or "") or None


async def _project_group_media_if_ready(job_id: str) -> None:
    """Best-effort room handoff after durable media and billing settlement."""
    from packages.core.services.room_generated_files import project_completed_room_media_job

    try:
        await project_completed_room_media_job(job_id)
    except Exception:  # noqa: BLE001
        # A generated result stays in its private Knowledge folder when the
        # room audience or policy changed. The completed-job sweeper retries
        # transient failures without resubmitting or rebilling the provider.
        logger.warning("Media job %s room-file publication deferred", job_id, exc_info=True)


def _video_worker_lease_live(params: dict | None, now: datetime | None = None) -> bool:
    """Whether a worker is still processing this video job right now."""
    lease_at_raw = str((params or {}).get("worker_lease_at") or "").strip()
    if not lease_at_raw:
        return False
    try:
        lease_at = _aware_utc(datetime.fromisoformat(lease_at_raw))
    except ValueError:
        return False
    if lease_at is None:
        return False
    return ((now or datetime.now(timezone.utc)) - lease_at).total_seconds() < VIDEO_WORKER_LEASE_SECONDS


def _video_progress(phase: str) -> dict[str, str]:
    """The ``params.progress`` value for a video job phase.

    Phases run submitting → generating → saving → done (or failed); a job
    with no progress yet is queued. Viewers show them as the job's steps.
    """
    return {"phase": phase, "at": datetime.now(timezone.utc).isoformat()}


async def _broadcast_video_progress(
    job_id: str, entity_id: str, workspace_id: str | None, phase: str,
) -> None:
    """Tell open viewers a video job moved to another phase. Best effort."""
    from packages.core.services.realtime import broadcast_media_job_update

    try:
        await broadcast_media_job_update(
            entity_id,
            {"id": job_id, "job_id": job_id, "status": "processing", "progress": _video_progress(phase)},
            workspace_id=workspace_id,
        )
    except Exception:
        logger.debug("Video job %s progress broadcast failed", job_id, exc_info=True)


async def _record_video_progress(job_id: str, phase: str) -> None:
    """Merge one phase into a video job's params without rewriting the rest."""
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import func, literal, update
    from sqlalchemy.dialects.postgresql import JSONB

    try:
        async with async_session() as db:
            row = (await db.execute(
                update(MediaJob)
                .where(MediaJob.id == job_id)
                .values(params=func.coalesce(MediaJob.params, literal({}, JSONB)).op("||")(
                    literal({"progress": _video_progress(phase)}, JSONB)
                ))
                .returning(MediaJob.entity_id, MediaJob.params["workspace_id"].astext)
            )).first()
            await db.commit()
    except Exception:
        logger.warning("Failed to record %s progress for video job %s", phase, job_id, exc_info=True)
        return
    if row:
        await _broadcast_video_progress(job_id, row[0], row[1] or None, phase)


async def _download_and_save_with_progress(
    video_url: str, prompt: str, model: str, job_id: str, *args: Any, **kwargs: Any,
) -> dict:
    await _record_video_progress(job_id, "saving")
    return await _download_and_save(video_url, prompt, model, job_id, *args, **kwargs)


async def _workspace_deleted_for_job(db, job) -> bool:
    from packages.core.models.workspace import Workspace
    from sqlalchemy import select

    workspace_id = _video_workspace_id(job)
    if not workspace_id:
        return False
    deleted_at = (await db.execute(
        select(Workspace.deleted_at).where(
            Workspace.id == workspace_id,
            Workspace.entity_id == job.entity_id,
        )
    )).scalar_one_or_none()
    return deleted_at is not None


async def _mark_video_job_processing(job_id: str) -> bool:
    """Claim a job for this worker unless it is terminal or another worker holds it.

    Duplicate deliveries of the same job (recovery sweeps re-enqueue jobs that
    are still polling) must not process it concurrently: the second writer
    finds the first one's finished file and fails a job that succeeded.
    A job whose workspace was deleted is failed here, never sent to a provider.
    """
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from packages.core.services.media_job_control import stop_open_media_jobs_for_workspace
    from sqlalchemy import select

    async with async_session() as db:
        job = (await db.execute(
            select(MediaJob).where(MediaJob.id == job_id).with_for_update()
        )).scalar_one_or_none()
        if not job:
            logger.error("Video job %s not found", job_id)
            return False
        if job.status in MEDIA_JOB_TERMINAL_STATUSES:
            logger.info("Video job %s already terminal (%s); skipping", job_id, job.status)
            return False
        params = dict(job.params or {})
        if job.status == MediaJobStatus.PROCESSING.value and _video_worker_lease_live(params):
            logger.info("Video job %s is being processed by another worker; skipping", job_id)
            return False
        if await _workspace_deleted_for_job(db, job):
            # Deleting the workspace already stopped its open jobs; this catches one queued after that.
            await stop_open_media_jobs_for_workspace(
                db, entity_id=job.entity_id, workspace_id=_video_workspace_id(job),
            )
            await db.commit()
            logger.info("Video job %s belongs to a deleted workspace; not sending it to the provider", job_id)
            return False

        job.status = MediaJobStatus.PROCESSING.value
        if not job.started_at:
            job.started_at = datetime.now(timezone.utc)
        params["worker_lease_at"] = datetime.now(timezone.utc).isoformat()
        # A recovery delivery resumes polling; keep the phase it reached.
        submitting = not params.get("provider_poll")
        if submitting:
            params["progress"] = _video_progress("submitting")
        job.params = params
        await db.commit()
        if submitting:
            await _broadcast_video_progress(
                job.id, job.entity_id, params.get("workspace_id"), "submitting",
            )
        return True


async def _finalize_video_job(job_id: str, result: dict[str, Any], *, force: bool = False) -> bool:
    """Persist a terminal media job state and always notify the user."""
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import select

    async with async_session() as db:
        job = (await db.execute(
            select(MediaJob).where(MediaJob.id == job_id)
        )).scalar_one_or_none()
        if not job:
            logger.error("Video job %s vanished from DB", job_id)
            return False
        if not force and job.status in MEDIA_JOB_TERMINAL_STATUSES and job.completed_at:
            logger.info("Video job %s already finalized as %s", job_id, job.status)
            return True

        params = dict(job.params or {})
        # A request that reached its provider is recorded even when it fails.
        reached_gateway = _job_reached_gateway(params, result)
        if "error" in result:
            job.status = MediaJobStatus.FAILED.value
            job.error = str(result.get("error") or "Unknown error")
            params["provider_poll_status"] = "failed"
            if reached_gateway and not job.byok:
                # Official tokens only; None when the provider reported none.
                job.cost_usd, _ = _official_video_cost(job, result)
        else:
            job.status = MediaJobStatus.COMPLETED.value
            job.error = None
            job.result_url = result.get("result_url")
            job.source_url = result.get("source_url")
            job.file_size = result.get("file_size")
            if result.get("duration_seconds"):
                job.duration_seconds = int(result["duration_seconds"])
                params["duration"] = job.duration_seconds
            from packages.core.services.usage_service import media_cost_credits

            cost, _ = _official_video_cost(job, result)
            job.cost_usd = 0 if job.byok else cost
            job.credits = 0 if job.byok or cost is None else media_cost_credits(cost)
            params["provider_poll_status"] = "completed"
            if result.get("document_id"):
                params["result_document_id"] = result["document_id"]

        try:
            # A failed request the gateway served is settled after commit, below.
            if not job.byok and job.status == MediaJobStatus.FAILED and not reached_gateway:
                from packages.core.services.credit_reservations import release_reservation_by_source

                await release_reservation_by_source(
                    db,
                    source_kind="media_job",
                    source_id=job.id,
                    reason=job.error or "video job failed",
                )
        except Exception:
            logger.warning("Video job %s reservation settlement failed", job.id, exc_info=True)

        params["provider_poll_completed_at"] = datetime.now(timezone.utc).isoformat()
        params["progress"] = _video_progress(
            "done" if job.status == MediaJobStatus.COMPLETED.value else "failed"
        )
        if result.get("provider_usage"):
            # The provider's usage as returned, so an audit can compare it with the bill.
            params["provider_usage"] = result["provider_usage"]
        job.params = params
        job.completed_at = datetime.now(timezone.utc)
        await _wake_parked_task(db, job)
        await db.commit()

        if job.byok:
            await _record_own_key_video(job, result, reached_gateway=reached_gateway)
        else:
            await _settle_platform_video(job, result, reached_gateway=reached_gateway)

        if job.status == MediaJobStatus.COMPLETED:
            await _project_group_media_if_ready(job.id)

        # Always push notification — success or failure.
        await _push_notification(job)
        return True


async def _remember_provider_poll(
    job_id: str,
    provider: str,
    poll_url: str,
    generation_id: str | None = None,
) -> None:
    """Persist enough provider state to resume polling after a process dies."""
    if not poll_url:
        return

    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import select

    try:
        async with async_session() as db:
            job = (await db.execute(
                select(MediaJob).where(MediaJob.id == job_id)
            )).scalar_one_or_none()
            if not job:
                logger.warning("Cannot store provider poll for missing video job %s", job_id)
                return
            params = dict(job.params or {})
            params["provider_poll"] = {
                "provider": provider,
                "poll_url": poll_url,
                "generation_id": generation_id or "",
                "saved_at": datetime.now(timezone.utc).isoformat(),
            }
            if generation_id:
                # The gateway's handle for this request; reconciles the job with its billing.
                params["generation_id"] = generation_id
            params["provider_poll_status"] = "pending"
            params["progress"] = _video_progress("generating")
            job.params = params
            await db.commit()
            entity_id, workspace_id = job.entity_id, params.get("workspace_id")
    except Exception:
        logger.warning("Failed to persist provider poll state for video job %s", job_id, exc_info=True)
        return
    await _broadcast_video_progress(job_id, entity_id, workspace_id, "generating")


def _aware_utc(value: datetime | None) -> datetime | None:
    if not value:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _job_age_seconds(job) -> float:
    started = _aware_utc(job.started_at) or _aware_utc(job.created_at)
    if not started:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - started).total_seconds())


async def recover_stale_video_jobs(
    *,
    stale_after_seconds: int = MEDIA_JOB_STALE_SECONDS,
    max_processing_seconds: int = MEDIA_JOB_MAX_PROCESSING_SECONDS,
    orphan_grace_seconds: int = MEDIA_JOB_ORPHAN_GRACE_SECONDS,
    limit: int = 20,
) -> dict:
    """Finalize or resume video jobs that got stranded mid-generation.

    Provider polling is persisted in ``media_jobs.params.provider_poll`` before
    the long poll begins. This sweeper uses that state to ask the provider for
    the latest status exactly once per tick, then writes a terminal result when
    the provider returns success/failure. Jobs without poll state eventually
    fail with a clear retryable error instead of staying stuck forever.
    """
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import or_, select

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=stale_after_seconds)
    stats = {
        "ok": True,
        "checked": 0,
        "completed": 0,
        "failed": 0,
        "still_pending": 0,
        "pending_requeued": 0,
        "failed_recovered": 0,
    }

    async with async_session() as db:
        pending_jobs = (await db.execute(
            select(MediaJob)
            .where(
                MediaJob.kind == "video",
                MediaJob.status == MediaJobStatus.PENDING,
                MediaJob.created_at <= cutoff,
            )
            .order_by(MediaJob.created_at.asc())
            .limit(limit)
        )).scalars().all()
        for job in pending_jobs:
            try:
                params = dict(job.params or {})
                params["recovery_dispatch_at"] = now.isoformat()
                job.params = params
                process_video_job_task.delay(job.id)
                stats["pending_requeued"] += 1
            except Exception as exc:  # noqa: BLE001
                await _finalize_video_job(
                    job.id,
                    {"error": f"Video worker dispatch failed: {_provider_exception_message(exc)}"},
                )
                stats["failed"] += 1
        if pending_jobs:
            await db.commit()

        processing_jobs = (await db.execute(
            select(MediaJob)
            .where(
                MediaJob.kind == "video",
                MediaJob.status == MediaJobStatus.PROCESSING,
                or_(MediaJob.started_at.is_(None), MediaJob.started_at <= cutoff),
            )
            .order_by(MediaJob.started_at.asc().nullsfirst(), MediaJob.created_at.asc())
            .limit(limit)
        )).scalars().all()

        failed_recoverable_jobs = (await db.execute(
            select(MediaJob)
            .where(
                MediaJob.kind == "video",
                MediaJob.status == MediaJobStatus.FAILED,
                MediaJob.error == COMPLETED_WITHOUT_VIDEO_URL_ERROR,
                MediaJob.completed_at >= now - timedelta(hours=24),
            )
            .order_by(MediaJob.completed_at.asc().nullsfirst(), MediaJob.created_at.asc())
            .limit(limit)
        )).scalars().all()

    for job in processing_jobs:
        stats["checked"] += 1
        params = job.params or {}
        if _video_worker_lease_live(params, now):
            # A worker is polling and saving this job right now; finishing it
            # here too would race its write and fail a clip that succeeded.
            stats["still_pending"] += 1
            continue
        poll_state = params.get("provider_poll") or {}
        poll_url = poll_state.get("poll_url") if isinstance(poll_state, dict) else ""
        age_seconds = _job_age_seconds(job)

        if not poll_url:
            if age_seconds >= orphan_grace_seconds:
                await _finalize_video_job(
                    job.id,
                    {
                        "error": (
                            "Video generation worker stopped before provider polling information "
                            "was saved. Please retry."
                        )
                    },
                )
                stats["failed"] += 1
            else:
                stats["still_pending"] += 1
            continue

        try:
            result = await _resume_video_job_from_provider(job)
        except Exception as exc:  # noqa: BLE001
            result = {"error": _provider_exception_message(exc)}

        if result.get("status") == "pending":
            if age_seconds >= max_processing_seconds:
                await _finalize_video_job(
                    job.id,
                    {
                        "error": (
                            f"Video generation timed out after {int(age_seconds)}s without a "
                            "final provider response. Please retry."
                        )
                    },
                )
                stats["failed"] += 1
            else:
                stats["still_pending"] += 1
            continue

        await _finalize_video_job(job.id, result)
        if "error" in result:
            stats["failed"] += 1
        else:
            stats["completed"] += 1

    for job in failed_recoverable_jobs:
        stats["checked"] += 1
        try:
            result = await _resume_video_job_from_provider(job)
        except Exception as exc:  # noqa: BLE001
            result = {"error": _provider_exception_message(exc)}

        if result.get("status") == "pending" or "error" in result:
            stats["still_pending"] += 1
            continue

        await _finalize_video_job(job.id, result, force=True)
        stats["completed"] += 1
        stats["failed_recovered"] += 1

    return stats


async def _resume_video_job_from_provider(job) -> dict[str, Any]:
    """Poll a stranded provider job once and download the result if complete."""
    from packages.core.contracts.media_job_output import media_job_output_kwargs

    params = job.params or {}
    poll_state = params.get("provider_poll") or {}
    poll_url = poll_state.get("poll_url") if isinstance(poll_state, dict) else ""
    if not poll_url:
        return {"status": "pending"}

    model = job.model or "bytedance/seedance-2.0"
    from packages.core.ai.runtime import (
        runtime_resolve_video_recovery_credentials,
    )

    stored_provider = str(poll_state.get("provider") or "").lower()
    async with _job_key_scope(job):
        credentials = await runtime_resolve_video_recovery_credentials(
            user_id=job.user_id or "",
            entity_id=job.entity_id,
            model=model,
            stored_provider=stored_provider,
            **({"platform_relay_binding": params["platform_model_relay"]} if "platform_model_relay" in params else {}),
        )
    api_key = credentials.api_key
    if stored_provider == "xai" or (model.startswith("xai/") and stored_provider != "vercel"):
        from packages.core.services.xai_video_transport import (
            XAI_BINDING_KEY, XaiTransportError, require_xai_job_binding, xai_poll_url,
        )

        try:
            bound_base = require_xai_job_binding(
                params.get(XAI_BINDING_KEY), entity_id=job.entity_id, model=model,
                base_url=credentials.base_url_override, api_key=api_key, is_byok=credentials.is_byok,
                is_platform_relay=credentials.is_platform_relay,
            )
            if stored_provider != "xai" or poll_url != xai_poll_url(bound_base, str(poll_state.get("generation_id") or "")):
                raise XaiTransportError("Grok recovery target does not match the saved job. Create a new video job.")
        except XaiTransportError as exc:
            return {"error": str(exc)}
    if not api_key:
        return {"error": "No API key configured to recover video generation"}

    if credentials.provider == "openrouter":
        provider = "openrouter"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://manor.ai",
            "X-Title": "Manor AI",
        }
        download_headers = {
            "Authorization": headers["Authorization"],
            "HTTP-Referer": "https://manor.ai",
        }
    elif credentials.provider == "vercel":
        from packages.core.services.vercel_ai_gateway import vercel_gateway_headers

        provider = "vercel"
        headers = vercel_gateway_headers(
            api_key=api_key,
            model=model,
            protocol="video",
            auth_method=params.get("vercel_auth_method") or "api-key",
        )
        download_headers = None
    else:
        provider = credentials.provider
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        # xAI-compatible APIs serve the MP4 from an authenticated content
        # endpoint on the same host (see XaiVideoAdapter).
        download_headers = {"Authorization": headers["Authorization"]} if provider == "xai" else None

    poll_result = await _check_provider_poll_once(
        poll_url,
        headers,
        provider=provider,
        generation_id=str(poll_state.get("generation_id") or ""),
        base_url=credentials.base_url_override if provider == "openrouter" else None,
        **({"relay_base_url": credentials.base_url_override} if credentials.is_platform_relay else {}),
    )
    if poll_result.get("status") == "pending" or "error" in poll_result:
        return poll_result

    video_url = poll_result.get("video_url") or ""
    if not video_url:
        return {"error": COMPLETED_WITHOUT_VIDEO_URL_ERROR}

    duration = normalize_video_duration(params.get("duration", job.duration_seconds or 5))
    resolution = normalize_video_resolution(model, params.get("resolution", "720p"))
    downloaded = await _download_and_save(
        video_url,
        job.prompt,
        model,
        job.id,
        job.entity_id,
        duration,
        resolution,
        output_name=params.get("output_name") or "",
        auth_headers=download_headers,
        workspace_id=params.get("workspace_id"),
        task_id=params.get("task_id"),
        agent_id=getattr(job, "agent_id", None),
        conversation_id=getattr(job, "conversation_id", None),
        user_id=getattr(job, "user_id", None),
        room_agent_run_id=getattr(job, "room_agent_run_id", None),
        with_audio=_seedance_bool(params.get("generate_audio")),
        has_video_input=bool(params.get("reference_video_urls")),
        **({"public_https_only": True} if credentials.is_platform_relay else {}),
        **media_job_output_kwargs(params),
    )
    return video_adapters.apply_provider_usage(downloaded, poll_result.get("provider_usage"))


def _provider_error_message(data: Any) -> str:
    if isinstance(data, dict):
        err = data.get("error") or data.get("message") or data.get("reason")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or err)
        if err:
            return str(err)
        nested = data.get("data") or data.get("result")
        if nested is not data:
            msg = _provider_error_message(nested)
            if msg:
                return msg
    return "Unknown error"


@asynccontextmanager
async def _video_http_client(**kwargs):
    kwargs.update(await active_relay_http_options())
    async with httpx.AsyncClient(**kwargs) as client:
        yield client


def _video_adapter_runtime(
    *, openrouter_base_url: str | None = None,
) -> video_adapters.VideoAdapterRuntime:
    resolved_openrouter_base = (openrouter_base_url or OPENROUTER_API_BASE_URL).rstrip("/")
    return video_adapters.VideoAdapterRuntime(
        http_client_cls=_video_http_client,
        media_api_timeout=MEDIA_API_TIMEOUT,
        ensure_public_url=_ensure_public_url,
        ensure_inline_data_url=_ensure_inline_data_url,
        public_url_kwargs=_public_url_kwargs,
        remember_provider_poll=_remember_provider_poll,
        poll_openrouter_generation=lambda poll_url, headers: _poll_video_generation(
            poll_url, headers, base_url=resolved_openrouter_base,
        ),
        poll_volcengine_task=_poll_volcengine_task,
        poll_generic_video_task=_poll_generic_video_task,
        download_and_save=_download_and_save_with_progress,
        extract_video_url=_extract_video_url,
        extract_task_id=_extract_task_id,
        provider_error_message=_provider_error_message,
        openrouter_api_url=lambda value: _openrouter_api_url(value, resolved_openrouter_base),
        normalize_duration=normalize_video_duration,
        normalize_resolution=normalize_video_resolution,
    )


async def _check_provider_poll_once(
    poll_url: str,
    headers: dict,
    *,
    provider: str,
    generation_id: str = "",
    base_url: str | None = None,
    relay_base_url: str | None = None,
) -> dict[str, Any]:
    """Read one provider poll endpoint and normalize pending/success/failure."""
    request_url = _openrouter_api_url(poll_url, base_url) if provider == "openrouter" else poll_url
    try:
        if provider == "xai":
            from packages.core.services.xai_video_transport import xai_request

            resp = await xai_request("GET", request_url, headers=headers)
        else:
            http_options = await relay_http_options(relay_base_url) if relay_base_url else {}
            async with httpx.AsyncClient(timeout=30.0, **http_options) as client:
                if provider == "vercel":
                    try:
                        operation = json.loads(generation_id)
                    except (TypeError, ValueError):
                        return {"error": "Vercel video recovery state is invalid"}
                    resp = await client.post(
                        request_url,
                        headers=headers,
                        json={"operation": operation},
                    )
                else:
                    resp = await client.get(request_url, headers=headers)
        try:
            data = resp.json()
        except Exception:
            data = {} if provider == "xai" else {"message": resp.text[:500]}
    except Exception as exc:
        if provider == "xai":
            return {"error": "Grok recovery request failed or its target is not allowed. Create a new video job."}
        logger.debug("Video provider poll failed once: %s", exc)
        return {"status": "pending"}

    if provider == "xai" and resp.status_code in _XAI_POLL_PENDING_HTTP_STATUSES:
        return {"status": "pending"}

    if provider == "xai" and (resp.status_code >= 400 or not isinstance(data, dict)):
        return {"error": "Grok provider poll failed. Check the relay and API key."}

    if resp.status_code >= 400:
        return {"error": f"Provider poll failed ({resp.status_code}): {_provider_error_message(data)}"}

    if provider == "xai":
        nested = data.get("data") if isinstance(data.get("data"), dict) else {}
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        provider_status = coerce_provider_media_status(data.get("status") or nested.get("status") or result.get("status"))
        if provider_status == MediaJobStatus.COMPLETED:
            return {"video_url": request_url.rstrip("/") + "/content"}
        if provider_status == MediaJobStatus.FAILED:
            return {"error": "Grok video generation failed."}
        # A missing status (even with a URL) is not completion. Never pass a
        # response URL to the credential-bearing content downloader.
        return {"status": "pending"}

    video_url = (
        video_adapters._vercel_video_result_url(data)
        if provider == "vercel"
        else _extract_video_url(data)
    )
    status = str(
        data.get("status")
        or (data.get("data") or {}).get("status")
        or (data.get("result") or {}).get("status")
        or ""
    ).lower()

    provider_status = coerce_provider_media_status(status)
    usage = video_adapters.provider_video_usage(data)
    if video_url and (not status or provider_status == MediaJobStatus.COMPLETED):
        return {"video_url": video_url, **({"provider_usage": usage} if usage else {})}
    if provider == "openrouter" and provider_status == MediaJobStatus.COMPLETED:
        return {"video_url": video_url or _openrouter_video_content_url(data, request_url, base_url)}
    if provider_status == MediaJobStatus.COMPLETED:
        if video_url:
            return {"video_url": video_url, **({"provider_usage": usage} if usage else {})}
        return video_adapters.apply_provider_usage({"error": "Provider completed without a video URL"}, usage)
    if provider_status == MediaJobStatus.FAILED:
        return video_adapters.apply_provider_usage({"error": f"Provider failed: {_provider_error_message(data)}"}, usage)

    return {"status": "pending"}


def _video_run_id(job) -> str | None:
    """The Workflow run that owns a video job; its usage rows are tied to that run."""
    params = getattr(job, "params", None) or {}
    return str(params.get("workflow_run_id") or params.get("run_id") or "").strip() or None


def _video_task_id(job) -> str | None:
    """The Task that started a video job; its usage rows are tied to that Task."""
    return str((getattr(job, "params", None) or {}).get("task_id") or "").strip() or None


def _video_workspace_id(job) -> str | None:
    return str((getattr(job, "params", None) or {}).get("workspace_id") or "").strip() or None


def _video_usage_scope(job, payer_entity_id: str | None):
    """The job's own scope with its archived scope laid over it.

    The job's entity, Workspace and payer are pinned, as for every hold: the
    archive only refines the user, agent, conversation, run and Task, and one
    that is malformed or names another entity is logged and never stops the
    charge (see ``metering.overlay_archived_scope``).
    """
    from dataclasses import replace

    from packages.core.services.metering import UsageScope, overlay_archived_scope

    params = getattr(job, "params", None) or {}
    base = UsageScope(
        entity_id=job.entity_id, workspace_id=_video_workspace_id(job), user_id=getattr(job, "user_id", None),
        agent_id=getattr(job, "agent_id", None), conversation_id=getattr(job, "conversation_id", None),
        operation_id=_video_run_id(job), task_id=_video_task_id(job), workflow_run_id=_video_run_id(job),
    )
    return replace(overlay_archived_scope(base, params.get("usage_scope")), payer_entity_id=payer_entity_id)


def _video_inputs(job, result: dict[str, Any] | None = None):
    """What a video job's price depends on beyond its model and tokens."""
    from packages.core.services.metering import VideoInputs

    params = job.params or {}
    result = result or {}
    return VideoInputs(
        resolution=normalize_video_resolution(job.model, params.get("resolution", "720p")),
        has_video_input=bool(params.get("reference_video_urls")),
        list_cost_usd=result.get("cost_usd"),
        list_pricing_source=result.get("pricing_source"),
        failed="error" in result,
    )


def _official_video_cost(job, result: dict[str, Any]) -> tuple[float | None, str]:
    """A video job's USD cost, and how it was priced (see ``metering.price_video_job``)."""
    from packages.core.services.metering import price_video_job

    price = price_video_job(job.model, result.get("provider_usage"), _video_inputs(job, result))
    return price.cost_usd, str(price.basis)


def _job_reached_gateway(params: dict[str, Any], result: dict[str, Any]) -> bool:
    """A request reached the gateway when it has a generation id or the provider returned usage."""
    return bool(params.get("generation_id")) or bool(result.get("provider_usage"))


async def _video_charge_exists(db, job_id: str) -> bool:
    from sqlalchemy import select

    from packages.core.models.billing import CreditUsageLog

    return (await db.scalar(
        select(CreditUsageLog.id).where(
            CreditUsageLog.media_job_id == job_id,
            CreditUsageLog.total_credit > 0,
        ).limit(1)
    )) is not None


async def _video_charge_credits(db, job_id: str) -> int:
    """The credits a job's charge rows already took: what its hold is consumed by."""
    from sqlalchemy import func, select

    from packages.core.models.billing import CreditUsageLog

    return int(await db.scalar(
        select(func.coalesce(func.sum(CreditUsageLog.total_credit), 0)).where(
            CreditUsageLog.media_job_id == job_id,
        )
    ) or 0)


async def _bill_usage(
    job,
    *,
    cost_usd: float | None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    pricing_source: str | None,
    byok_estimate_usd: float | None = None,
) -> bool | None:
    """Record a video call's usage on the scope archived on its job.

    A platform job's cost is charged as credits. An own-key job's row carries
    its tokens and an optional estimate, never a charge: the provider bills the
    user, and ``meter_usage`` writes it as BYOK.

    A platform charge settles the job's hold in the same transaction (the
    writer consumes it by the credits charged); a job whose hold row is gone
    is still charged to its pinned payer.

    Returns True when the job is charged, False when nothing was billable, and
    None when billing failed. A caller keeps the hold on None so the lapse
    reconciler can retry the charge.
    """
    try:
        from packages.core.constants.plans import is_cloud
        from packages.core.database import async_session
        from packages.core.services.metering import Price, ReservationRef, UsageEvent, meter_usage

        if not job.byok and (cost_usd is None or cost_usd <= 0):
            return False
        async with async_session() as db:
            if is_cloud() and not job.byok:
                from sqlalchemy import select

                from packages.core.models.media_job import MediaJob

                # Finalization and recovery must check and charge under the same
                # lock: for a job whose hold has ended it is the only fence.
                locked = (await db.execute(
                    select(MediaJob.id).where(MediaJob.id == job.id).with_for_update()
                )).scalar_one_or_none()
                if locked is None:
                    logger.warning("Video job %s is gone; nothing to fence its charge on", job.id)
                    return None
                if await _video_charge_exists(db, job.id):
                    # Charged by the old two-transaction path, whose consume may
                    # never have landed: settle the hold here, under the same lock.
                    await _consume_charged_video_hold(db, job)
                    await db.commit()
                    return True
            result = await meter_usage(
                db,
                UsageEvent(
                    kind="video", model=job.model or "bytedance/seedance-2.0", source="tool:video",
                    byok=bool(job.byok), prompt_tokens=int(prompt_tokens or 0),
                    completion_tokens=int(completion_tokens or 0),
                    units=int(job.duration_seconds or 0), media_job_id=job.id,
                ),
                scope=_video_usage_scope(job, await _media_job_payer(db, job)),
                price=(
                    Price(None, pricing_source, estimate_usd=byok_estimate_usd)
                    if job.byok else Price(float(cost_usd), pricing_source)
                ),
                # An own-key job holds no platform credits.
                reservation=None if job.byok else ReservationRef("media_job", job.id, if_missing="charge"),
                strict=True,
            )
            await db.commit()
            await _refresh_run_usage_summary(db, job)
            # A hold already consumed means this job's charge already landed.
            return bool(result.charged or result.deduplicated)
    except Exception:
        logger.warning("Video job %s billing failed", job.id, exc_info=True)
        return None


async def _refresh_run_usage_summary(db, job) -> None:
    """A clip can settle after its run ended: bring that run's usage summary up to date. Best effort."""
    try:
        from packages.core.services.workflow_run_usage import refresh_usage_summary_if_settled

        await refresh_usage_summary_if_settled(db, _video_run_id(job))
    except Exception:  # noqa: BLE001 - the trace computes it live; the session closes unused
        logger.warning("usage summary refresh failed job=%s", job.id, exc_info=True)


async def _consume_charged_video_hold(db, job) -> None:
    """Consume the active hold of a job already charged, inside the caller's transaction.

    Locks the payer Entity and then the hold, the order every settlement takes.
    The hold is consumed by what the job's charge rows took, as the writer
    consumes a hold by the credits it charged (``job.credits`` can still be the
    creation estimate of a job that failed).
    """
    from packages.core.services.credit_reservations import (
        _lock_entity,
        consume_reservation_by_source,
        reservation_payer_by_source,
    )

    payer = await reservation_payer_by_source(db, source_kind="media_job", source_id=job.id)
    if payer is None:
        return
    await _lock_entity(db, payer)
    await consume_reservation_by_source(
        db, source_kind="media_job", source_id=job.id,
        consumed_credits=await _video_charge_credits(db, job.id),
    )


async def _record_unknown_video_cost(job, *, pricing_source: str = "unknown") -> bool:
    """Log a platform video call with no known cost: a failed gateway request, or an unpriced model."""
    try:
        from packages.core.database import async_session
        from packages.core.services.metering import Price, UsageEvent, meter_usage

        async with async_session() as db:
            result = await meter_usage(
                db,
                UsageEvent(
                    kind="video", model=job.model or "bytedance/seedance-2.0", source="tool:video",
                    units=int(job.duration_seconds or 0), media_job_id=job.id,
                ),
                scope=_video_usage_scope(job, await _media_job_payer(db, job)),
                price=Price(None, pricing_source),
                strict=True,
            )
            await db.commit()
            await _refresh_run_usage_summary(db, job)
            return bool(result.recorded)
    except Exception:
        logger.warning("Video job %s unknown-cost record failed", job.id, exc_info=True)
        return False


async def _record_own_key_video(job, result: dict[str, Any], *, reached_gateway: bool) -> None:
    """Record an own-key video call as a BYOK token row: an estimated cost, never a charge.

    The user's provider bills the call, so no credit is deducted. The row keeps the
    provider's token counts, or for a completed call without them the catalog's
    estimated completion tokens (see ``metering.price_own_key_video``). A provider
    count at a model's token price also gets an approximate cost (``byok_estimate``);
    otherwise the row keeps no cost.
    """
    if job.status != MediaJobStatus.COMPLETED and not reached_gateway:
        return
    from packages.core.services.metering import price_own_key_video

    price, prompt_tokens, completion_tokens = price_own_key_video(
        job.model, result.get("provider_usage"), _video_inputs(job, result),
        completed=job.status == MediaJobStatus.COMPLETED,
        list_completion_tokens=int(result.get("completion_tokens") or 0),
    )
    await _bill_usage(
        job,
        cost_usd=None,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        pricing_source=price.basis,
        byok_estimate_usd=price.estimate_usd,
    )


async def _settle_platform_video(job, result: dict[str, Any], *, reached_gateway: bool) -> None:
    """Bill a platform video job's gateway call and settle its reservation."""
    if job.status == MediaJobStatus.COMPLETED and job.cost_usd is None:
        # No gateway cost and no table price: keep the row, flag it, charge nothing.
        pricing_source = str(result.get("pricing_source") or "unpriced")
        logger.warning("Video job %s has no cost (pricing_source=%s)", job.id, pricing_source)
        await _record_unknown_video_cost(job, pricing_source=pricing_source)
        await _release_video_reservation(job.id, "video completed without a known cost")
    elif job.status == MediaJobStatus.COMPLETED and job.cost_usd:
        _, pricing_source = _official_video_cost(job, result)
        billed = await _bill_usage(
            job,
            cost_usd=job.cost_usd,
            prompt_tokens=int(result.get("prompt_tokens") or 0),
            completion_tokens=int(result.get("completion_tokens") or 0),
            pricing_source=pricing_source,
        )
        if billed is None:
            # Billing raised: keep the hold so the lapse reconciler retries the charge.
            return
        # A charge consumed its hold in the same transaction.
    elif job.status == MediaJobStatus.COMPLETED:
        await _release_video_reservation(job.id, "video completed without billable cost")
    elif reached_gateway:
        await _settle_failed_gateway_call(job, result)


async def _settle_failed_gateway_call(job, result: dict[str, Any]) -> None:
    """Bill a failed video request the provider served, at its official tokens.

    A failed job whose provider reported no tokens has no official cost: it is
    logged with a NULL cost and charges nothing. The media job keeps its
    generation id for reconciliation.
    """
    cost = job.cost_usd
    if cost is None:
        await _record_unknown_video_cost(job)
        await _release_video_reservation(job.id, job.error or "video job failed")
        return
    if cost <= 0:
        await _release_video_reservation(job.id, job.error or "video job failed")
        return
    usage = result.get("provider_usage") or {}
    billed = await _bill_usage(
        job,
        cost_usd=cost,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        pricing_source="official_tokens",
    )
    if billed is None:
        # Billing raised: keep the hold so the lapse reconciler retries the charge.
        logger.warning("Video job %s keeps its hold until its charge lands", job.id)
        return
    if not billed:
        # A charge consumed its hold in the same transaction; nothing billable releases it.
        await _release_video_reservation(job.id, job.error or "video job failed")


async def _consume_video_reservation(job_id: str, consumed_credits: int | None) -> None:
    try:
        from packages.core.database import async_session
        from packages.core.services.credit_reservations import consume_reservation_by_source

        async with async_session() as db:
            await consume_reservation_by_source(
                db,
                source_kind="media_job",
                source_id=job_id,
                consumed_credits=consumed_credits,
            )
            await db.commit()
    except Exception:
        logger.warning("Video job %s reservation consume failed", job_id, exc_info=True)


async def _release_video_reservation(job_id: str, reason: str) -> None:
    try:
        from packages.core.database import async_session
        from packages.core.services.credit_reservations import release_reservation_by_source

        async with async_session() as db:
            await release_reservation_by_source(
                db,
                source_kind="media_job",
                source_id=job_id,
                reason=reason,
            )
            await db.commit()
    except Exception:
        logger.warning("Video job %s reservation release failed", job_id, exc_info=True)


async def reconcile_lapsed_media_reservation(job_id: str) -> str:
    """Settle a video hold whose TTL ended unsettled, from its job.

    ``_finalize_video_job`` commits the job before billing it, so a failed
    ledger write or a worker that died there leaves a billable job uncharged
    and its hold active. Bill such a job once (its own usage row is the
    fence), then settle the hold. A job still running keeps its hold.

    Returns ``charged``, ``settled``, ``released``, ``pending`` or ``retry``.
    """
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from packages.core.services.credit_reservations import LAPSED_RESERVATION_GRACE_SECONDS

    async with async_session() as db:
        job = await db.get(MediaJob, job_id)
        if job is not None:
            db.expunge(job)
        charged_credits = await _video_charge_credits(db, job_id) if job is not None else 0
    finished_before = datetime.now(timezone.utc) - timedelta(seconds=LAPSED_RESERVATION_GRACE_SECONDS)
    if job is not None and (
        job.status not in (MediaJobStatus.COMPLETED.value, MediaJobStatus.FAILED.value)
        or job.completed_at is None
        or job.completed_at > finished_before
    ):
        return "pending"
    cost = float(job.cost_usd or 0) if job is not None and not job.byok else 0.0
    if charged_credits > 0:
        # Already charged (the old two-transaction path): the hold is consumed
        # by what the charge took, not by ``job.credits``, which can still be
        # the creation estimate of a job that failed.
        await _consume_video_reservation(job_id, charged_credits)
        return "settled"
    if cost <= 0:
        await _release_video_reservation(job_id, "lapsed with nothing billable")
        return "released"
    usage = (job.params or {}).get("provider_usage") or {}
    billed = await _bill_usage(
        job,
        cost_usd=cost,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        pricing_source="official_tokens",
    )
    if not billed:
        return "retry"
    # The charge consumed the hold in the same transaction.
    logger.warning("Charged video job %s whose billing never landed", job_id)
    return "charged"


async def _push_notification(job) -> None:
    """Notify user of video job completion via unified dispatcher."""
    if job.status == MediaJobStatus.COMPLETED and (job.params or {}).get("workflow_run_id"):
        # A Workflow run reports its own outcome. Each clip finishing quietly
        # keeps mid-run progress out of the user's notifications; failures
        # still notify, since a stuck run may have no other signal.
        return
    from packages.core.services.notify import notify

    prompt_preview = job.prompt[:50] if job.prompt else "Video"
    if job.status == MediaJobStatus.COMPLETED:
        title = f"Video ready: {prompt_preview}..."
        body = "Your video has been generated successfully."
    else:
        title = f"Video failed: {prompt_preview}..."
        body = job.error[:200] if job.error else "Unknown error"
    document_id = (job.params or {}).get("result_document_id")
    link = f"/viewer/{document_id}" if job.status == MediaJobStatus.COMPLETED and document_id else None
    display_resolution = normalize_video_resolution(
        job.model,
        (job.params or {}).get("resolution", "720p"),
    )

    await notify(
        entity_id=job.entity_id,
        user_id=getattr(job, "user_id", None) or "",
        type="video",
        title=title,
        body=body,
        link=link,
        meta={
            "broadcast_event": "video_ready",
            "job_id": job.id,
            "document_id": document_id,
            "conversation_id": job.conversation_id,
            "status": job.status,
            "result_url": job.result_url,
            "error": job.error,
            "prompt": job.prompt[:100],
            "duration": job.duration_seconds,
            "resolution": display_resolution,
            "model": job.model,
        },
        workspace_id=str((job.params or {}).get("workspace_id") or "").strip() or None,
        channels=["db", "broadcast"],
    )


async def _call_video_api(job_id: str) -> dict:
    """Generate video through the adapter selected for the stored job model."""
    from packages.core.database import async_session
    from packages.core.models.media_job import MediaJob
    from sqlalchemy import select

    async with async_session() as db:
        job = (await db.execute(
            select(MediaJob).where(MediaJob.id == job_id)
        )).scalar_one_or_none()
        if not job:
            return {"error": "Job not found"}

    model = job.model or "bytedance/seedance-2.0"
    params = job.params or {}
    stored_adapter_name = str(params.get("video_adapter") or "").strip()
    from packages.core.ai.runtime import (
        runtime_resolve_video_generation_credentials,
    )
    async with _job_key_scope(job):
        credentials = await runtime_resolve_video_generation_credentials(
            user_id=job.user_id or "",
            entity_id=job.entity_id,
            model=model,
            stored_adapter_name=stored_adapter_name,
            openrouter_adapter_name=video_adapters.OpenRouterVideoAdapter.adapter_name,
            vercel_adapter_name=video_adapters.VercelGatewayVideoAdapter.adapter_name,
            **({"platform_relay_binding": params["platform_model_relay"]} if "platform_model_relay" in params else {}),
        )
    provider = credentials.provider
    api_key = credentials.api_key
    base_url_override = credentials.base_url_override
    if stored_adapter_name == "xai" or (model.startswith("xai/") and stored_adapter_name != video_adapters.VercelGatewayVideoAdapter.adapter_name):
        from packages.core.services.xai_video_transport import XAI_BINDING_KEY, XaiTransportError, require_xai_job_binding

        try:
            require_xai_job_binding(
                params.get(XAI_BINDING_KEY), entity_id=job.entity_id, model=model,
                base_url=base_url_override, api_key=api_key, is_byok=credentials.is_byok,
                is_platform_relay=credentials.is_platform_relay,
            )
            if stored_adapter_name != "xai":
                raise XaiTransportError("Grok video requires the saved BYOK adapter. Create a new video job.")
        except XaiTransportError as exc:
            return {"error": str(exc)}
    if not api_key:
        return {"error": "No API key configured for video generation"}

    wants_native_seedance_reference_audio = bool(
        params.get("reference_video_urls")
        or params.get("audio_reference_urls")
        or params.get("audio_reference_url")
        or _seedance_bool(params.get("generate_audio"))
    )
    if api_key.startswith("sk-or-") and provider == "bytedance" and wants_native_seedance_reference_audio and not credentials.is_platform_relay:
        return {
            "error": (
                "Seedance reference video/audio and native generated audio require Manor's "
                "official Volcengine/Seedance API route. Configure a native Seedance/Volcengine "
                "key or remove reference_video_urls/audio_reference_urls/generate_audio."
            )
        }

    adapter = (
        video_adapters.video_adapter_by_name(stored_adapter_name)
        if stored_adapter_name
        else video_adapters.select_video_generation_adapter(
            model=model,
            provider=provider,
            api_key=api_key,
            **({"is_platform_relay": True} if credentials.is_platform_relay else {}),
        )
    )
    if not adapter:
        return {
            "error": (
                f"No video adapter for {provider or 'this'} model. "
                "Use OpenRouter or choose Seedance/Kling."
            )
        }
    if (
        adapter.adapter_name == video_adapters.OpenRouterVideoAdapter.adapter_name
        and not api_key.startswith("sk-or-")
    ):
        return {"error": "Stored OpenRouter video route requires an OpenRouter API key."}
    if (
        adapter.adapter_name != video_adapters.OpenRouterVideoAdapter.adapter_name
        and api_key.startswith("sk-or-") and not credentials.is_platform_relay
    ):
        return {"error": f"Stored {adapter.adapter_name} video route requires a native provider API key."}
    runtime = _video_adapter_runtime(
        openrouter_base_url=base_url_override if provider == "openrouter" else None,
    )
    from packages.core.services.model_gateway import ModelGatewayRoute

    relay_token = active_model_relay.set(
        ModelGatewayRoute(api_key, base_url_override, provider, "official") if credentials.is_platform_relay else None
    )
    try:
        for attempt in range(VIDEO_SUBMIT_ATTEMPTS):
            try:
                return await adapter.submit(job, api_key, base_url_override, runtime)
            except video_adapters.ProviderSubmitUnavailable as exc:
                # The provider refused work before accepting a paid job.
                if attempt + 1 >= VIDEO_SUBMIT_ATTEMPTS:
                    return {"error": str(exc), "submit_refused": True}
                delay = VIDEO_SUBMIT_RETRY_DELAY_SECONDS * (3 ** attempt)
                logger.info("Video job %s submit refused (%s); retrying in %.0fs", job.id, exc, delay)
                await asyncio.sleep(delay)
    finally:
        active_model_relay.reset(relay_token)
    return {"error": "Video provider did not accept the job."}


def _media_provider_model(model: str) -> str:
    return video_adapters.native_video_model(model)


def _normalize_volcengine_base_url(base_url: str | None) -> str:
    return video_adapters.normalize_volcengine_base_url(base_url)


def _volcengine_base_url_candidates(base_url: str | None) -> list[str]:
    return video_adapters.volcengine_base_url_candidates(base_url)


def _seedance_duration(value) -> int:
    return normalize_video_duration(value)


def _seedance_bool(value) -> bool:
    return video_adapters.seedance_bool(value)


def _seedance_reference_media_blocked_by_frames(params: dict[str, Any]) -> bool:
    return video_adapters.seedance_reference_media_blocked_by_frames(params)


def _public_url_kwargs(public_base_url: str = "") -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "allow_data_uri": False,
        "expires_in_seconds": MEDIA_REFERENCE_URL_EXPIRES_SECONDS,
    }
    if public_base_url:
        kwargs["public_base_url"] = public_base_url
    return kwargs


async def _seedance_image_content(
    url: str,
    entity_id: str,
    role: str | None = None,
    *,
    public_base_url: str = "",
) -> dict:
    return await _seedance_media_content(
        url,
        entity_id,
        media_type="image",
        role=role,
        public_base_url=public_base_url,
    )


async def _seedance_media_content(
    url: str,
    entity_id: str,
    *,
    media_type: str,
    role: str | None = None,
    public_base_url: str = "",
) -> dict:
    field = f"{media_type}_url"
    item = {
        "type": field,
        field: {
            "url": await _ensure_public_url(url, entity_id, **_public_url_kwargs(public_base_url))
        },
    }
    if role:
        item["role"] = role
    return item


def _extract_task_id(data: dict) -> str:
    data_obj = data.get("data") or {}
    return (
        data.get("id")
        or data.get("task_id")
        or data.get("taskId")
        or data_obj.get("id")
        or data_obj.get("task_id")
        or data_obj.get("taskId")
        or ""
    )


def _openrouter_api_url(path_or_url: str, base_url: str | None = None) -> str:
    """Normalize OpenRouter relative polling/content paths to absolute URLs."""
    value = str(path_or_url or "").strip()
    if value.startswith("http://") or value.startswith("https://"):
        return value
    api_base = (base_url or OPENROUTER_API_BASE_URL).rstrip("/")
    if value.startswith("/api/v1/") and api_base == OPENROUTER_API_BASE_URL:
        return f"https://openrouter.ai{value}"
    return f"{api_base}/{value.lstrip('/')}"


def _openrouter_video_job_id(data: dict[str, Any], poll_url: str) -> str:
    """Return the OpenRouter video job id, preferring the polling URL path."""
    try:
        path = urlsplit(_openrouter_api_url(poll_url)).path.rstrip("/")
        if path:
            tail = path.rsplit("/", 1)[-1]
            if tail and tail != "videos":
                return tail
    except Exception:
        pass
    return str(data.get("id") or (data.get("data") or {}).get("id") or "").strip()


def _openrouter_video_content_url(
    data: dict[str, Any], poll_url: str, base_url: str | None = None,
) -> str:
    """Fallback download URL for completed OpenRouter jobs without unsigned URLs."""
    job_id = _openrouter_video_job_id(data, poll_url)
    if not job_id:
        return ""
    api_base = (base_url or OPENROUTER_API_BASE_URL).rstrip("/")
    return f"{api_base}/videos/{job_id}/content?index=0"


def _normalize_kling_base_url(base_url: str | None) -> str:
    return video_adapters.normalize_kling_base_url(base_url)


def _kling_base_url_candidates(base_url: str | None) -> list[str]:
    return video_adapters.kling_base_url_candidates(base_url)


def _is_official_kling_base(base_url: str) -> bool:
    return video_adapters.is_official_kling_base(base_url)


def _kling_official_model_and_mode(native_model: str, params: dict[str, Any]) -> tuple[str, str]:
    return video_adapters.kling_official_model_and_mode(native_model, params)


def _kling_payload_for_base(
    *,
    base: str,
    native_model: str,
    prompt: str,
    duration: int,
    aspect_ratio: str,
    resolution: str,
    first_frame_url: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    return video_adapters.kling_payload_for_base(
        base=base,
        native_model=native_model,
        prompt=prompt,
        duration=duration,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        first_frame_url=first_frame_url,
        params=params,
    )


async def _call_volcengine_seedance_api(job, api_key: str, base_url: str | None) -> dict:
    """Call Volcengine Seedance native async task API."""
    return await video_adapters.VolcengineSeedanceAdapter().submit(
        job,
        api_key,
        base_url,
        _video_adapter_runtime(),
    )


async def _call_kling_api(job, api_key: str, base_url: str | None) -> dict:
    """Call Kling native async video API."""
    return await video_adapters.KlingVideoAdapter().submit(
        job,
        api_key,
        base_url,
        _video_adapter_runtime(),
    )


async def _call_atlascloud_api(job, api_key: str, base_url: str | None) -> dict:
    """Call Atlas Cloud unified video API (BYOK-only)."""
    return await video_adapters.AtlasCloudVideoAdapter().submit(
        job,
        api_key,
        base_url,
        _video_adapter_runtime(),
    )


def _extract_video_url(value) -> str:
    """Best-effort recursive extraction across native video provider shapes."""
    if isinstance(value, dict):
        for key in ("video_url", "videoUrl", "url", "file_url", "fileUrl"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.startswith("http"):
                return candidate
        for key in ("unsigned_urls", "videos", "output", "outputs", "content", "data", "result"):
            found = _extract_video_url(value.get(key))
            if found:
                return found
        for child in value.values():
            found = _extract_video_url(child)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_video_url(item)
            if found:
                return found
    elif isinstance(value, str) and value.startswith("http") and any(ext in value.lower() for ext in (".mp4", ".webm", ".mov")):
        return value
    return ""


async def _poll_volcengine_task(poll_url: str, headers: dict, *, timeout: float = 420.0) -> dict[str, Any]:
    """The completed task payload: its video URL and the usage it reports."""
    deadline = time.monotonic() + timeout
    interval = 5.0
    async with _video_http_client(timeout=30.0) as client:
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            interval = min(interval * 1.2, 15.0)
            try:
                resp = await client.get(poll_url, headers=headers)
                data = resp.json()
            except Exception as exc:
                logger.debug("Volcengine poll error: %s", exc)
                continue
            status = str(data.get("status") or (data.get("data") or {}).get("status") or "").lower()
            provider_status = coerce_provider_media_status(status)
            if provider_status == MediaJobStatus.COMPLETED:
                return data
            if provider_status == MediaJobStatus.FAILED:
                raise RuntimeError(f"Seedance generation failed: {_provider_error_message(data)}")
    raise ProviderPollTimeout(f"Seedance generation still pending after {timeout}s")


async def _poll_generic_video_task(poll_url: str, headers: dict, *, timeout: float = 420.0, provider: str = "") -> str:
    deadline = time.monotonic() + timeout
    interval = 5.0
    async with AsyncExitStack() as stack:
        client = None if provider == "xai" else await stack.enter_async_context(_video_http_client(timeout=30.0))
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            interval = min(interval * 1.2, 15.0)
            try:
                if provider == "xai":
                    from packages.core.services.xai_video_transport import xai_request

                    resp = await xai_request("GET", poll_url, headers=headers)
                    if resp.status_code in _XAI_POLL_PENDING_HTTP_STATUSES:
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError("Grok video polling failed. Check the relay and API key.")
                else:
                    resp = await client.get(poll_url, headers=headers)
                data = resp.json()
            except Exception as exc:
                if provider == "xai":
                    raise RuntimeError("Grok video polling failed or its target is not allowed.") from None
                logger.debug("Video poll error: %s", exc)
                continue
            status = str(data.get("status") or (data.get("data") or {}).get("status") or "").lower()
            provider_status = coerce_provider_media_status(status)
            if provider_status == MediaJobStatus.COMPLETED:
                return _extract_video_url(data)
            if provider_status == MediaJobStatus.FAILED:
                if provider == "xai":
                    raise RuntimeError("Grok video generation failed.")
                raise RuntimeError(f"Video generation failed: {_provider_error_message(data)}")
    raise ProviderPollTimeout(f"Video generation still pending after {timeout}s")


async def _build_frame_images(
    params: dict,
    entity_id: str,
    *,
    public_base_url: str = "",
) -> list[dict]:
    return await video_adapters.build_openrouter_frame_images(
        params,
        entity_id,
        runtime=_video_adapter_runtime(),
        public_base_url=public_base_url,
    )


_LEGACY_MEDIA_OUTPUT = object()


async def _download_and_save(
    video_url: str, prompt: str, model: str, job_id: str,
    entity_id: str, duration: int, resolution: str,
    *, output_name: str = "", auth_headers: dict | None = None,
    workspace_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    user_id: str | None = None,
    room_agent_run_id: str | None = None,
    with_audio: bool = False,
    has_video_input: bool = False,
    output_contract: object = _LEGACY_MEDIA_OUTPUT,
    public_https_only: bool = False,
) -> dict:
    """Download video from URL, save to entity FS, register as KB document."""
    from packages.core.contracts.media_job_output import MediaJobOutputContract
    from packages.core.services.entity_fs import get_entity_root, write_entity_file_atomic

    # Only jobs created before the output contract existed may use the old
    # resolver. Malformed/present contracts never downgrade to legacy naming.
    prepared_output = (
        None if output_contract is _LEGACY_MEDIA_OUTPUT
        else MediaJobOutputContract.from_dict(output_contract)
    )
    content_type = ""
    if video_url.startswith("data:"):
        try:
            header, encoded = video_url.split(",", 1)
            content_type = header[5:].split(";", 1)[0].strip().lower()
            video_bytes = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("Provider returned invalid base64 video data") from exc
    else:
        dl_headers = auth_headers or {}
        if str(model).startswith("xai/"):
            from packages.core.services.xai_video_transport import XAI_MAX_VIDEO_BYTES, xai_request

            resp = await xai_request("GET", video_url, headers=dl_headers, timeout=120.0, max_bytes=XAI_MAX_VIDEO_BYTES)
            if resp.status_code >= 400:
                raise RuntimeError("Grok video download failed. Check the relay and API key.")
            video_bytes = resp.content
            content_type = resp.headers.get("content-type", "")
        else:
            public_https_only = public_https_only or active_model_relay.get() is not None
            http_options = await relay_http_options(video_url) if public_https_only else {"follow_redirects": True}
            async with httpx.AsyncClient(timeout=120.0, **http_options) as client:
                resp = await client.get(video_url, headers=dl_headers)
                resp.raise_for_status()
                video_bytes = resp.content
                content_type = resp.headers.get("content-type", "")
    if not video_bytes:
        raise RuntimeError("Provider returned an empty video file")

    ext = ".webm" if "webm" in content_type else ".mp4"

    if room_agent_run_id:
        from packages.core.services.room_generated_files import store_room_media_bytes

        document_id = await store_room_media_bytes(
            job_id=job_id, content=video_bytes, extension=ext,
            mime_type="video/webm" if ext == ".webm" else "video/mp4",
        )
        return {
            "result_url": f"group-document:{document_id}",
            "document_id": document_id,
            "source_url": video_url,
            "file_size": len(video_bytes),
            "duration_seconds": duration,
            **_estimated_video_usage(
                model, duration, resolution,
                with_audio=with_audio, has_video_input=has_video_input,
            ),
        }

    entity_root = get_entity_root(entity_id)
    from packages.core.services.generated_media_naming import (
        build_generated_media_target,
        resolve_workspace_artifact_base_dir,
        scope_workspace_artifact_path,
        workspace_artifact_default_dir,
        workspace_storage_root,
        workspace_task_artifact_dir,
    )
    workspace_base_dir = await resolve_workspace_artifact_base_dir(
        entity_id=entity_id,
        workspace_id=workspace_id,
        task_id=None if prepared_output is not None else task_id,
    )
    write_precondition = None
    if prepared_output is not None:
        from packages.core.ai.runtime.authorization_receipts import RuntimeToolAuthorizationWriteError

        plan = prepared_output.plan
        # A heavy worker runs this job in its own loop, inside the Workflow's
        # artifact scope, so the resolved base may be that run's archive. The
        # plan is checked against the Workspace home and its archives instead.
        home_dir = workspace_storage_root(workspace_base_dir) or workspace_base_dir
        allowed_bases = {
            workspace_base_dir,
            home_dir,
            workspace_task_artifact_dir(home_dir, task_id),
        }
        archive_suffix = plan.artifact_base_dir.removeprefix(f"{home_dir}/")
        archive_parts = archive_suffix.split("/")
        if (
            home_dir
            and plan.artifact_base_dir.startswith(f"{home_dir}/")
            and not {"", ".", ".."} & set(archive_parts)
            and (
                (len(archive_parts) == 2 and archive_parts[0] in {"workflow", "runs"})
                # A run working on a WorkflowProject makes its clips in the
                # project's folder (or a take inside it), not a run archive.
                or project_production_root(archive_suffix) == archive_suffix
            )
        ):
            # The server persisted this exact plan before provider submission;
            # retries keep its lineage identity independently of worker context.
            allowed_bases.add(plan.artifact_base_dir)
        if plan.artifact_base_dir not in allowed_bases:
            raise RuntimeToolAuthorizationWriteError("Video output Workspace changed after authorization")
        prepared_output.validate_scope(
            job_id=job_id,
            entity_id=entity_id,
            user_id=user_id,
            workspace_id=workspace_id,
            task_id=task_id,
            artifact_base_dir=plan.artifact_base_dir,
        )
        requested_name = scope_workspace_artifact_path(
            output_name, plan.artifact_base_dir, preserve_leaf_default=True,
        )
        if requested_name != plan.requested_name:
            raise RuntimeToolAuthorizationWriteError("Video output name changed after authorization")
        target = plan.target_for_extension(ext)
        expected_path = os.path.abspath(os.path.join(entity_root, target.rel_path))

        def write_precondition(path: str, target_exists: bool, resolved_path: str) -> None:
            # This explicit guard survives the worker handoff. An expired
            # originating tool ContextVar/lease is neither required nor reused.
            if (
                path != target.rel_path
                or os.path.abspath(resolved_path) != expected_path
                or os.path.realpath(expected_path) != expected_path
                or target_exists
            ):
                raise RuntimeToolAuthorizationWriteError("Video output target changed after authorization")
    else:
        target = build_generated_media_target(
            prompt=prompt,
            desired_name=scope_workspace_artifact_path(
                output_name,
                workspace_base_dir,
                preserve_leaf_default=True,
            ),
            ext=ext,
            fallback="generated-video",
            default_dir=workspace_artifact_default_dir(workspace_base_dir, WorkspaceArtifactDir.VIDEOS.value),
            entity_root=entity_root,
        )
    filepath = write_entity_file_atomic(
        entity_id,
        target.rel_path,
        video_bytes,
        expected_size=len(video_bytes),
        allow_empty=False,
        write_precondition=write_precondition,
    )

    local_url = entity_fs_open_url(entity_id, target.rel_path)
    logger.info("Video job %s saved: %s (%d bytes)", job_id, filepath, len(video_bytes))

    # Register as KB document
    document_id = None
    try:
        from sqlalchemy import select

        from packages.core.database import async_session
        from packages.core.models.document import Document
        from packages.core.services.document_metadata import merge_document_metadata
        from packages.core.services.knowledge_sync import sync_file_to_knowledge

        sync = await sync_file_to_knowledge(
            entity_id=entity_id,
            abs_path=filepath,
            entity_root=entity_root,
            source="ai_generated",
            created_by=user_id or "ai-agent",
            force=True,
            workspace_id=workspace_id,
            task_id=task_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            user_id=user_id,
            tool_name="generate_video",
        )
        document_id = sync.document_id if sync.synced else None
        async with async_session() as db:
            doc = None
            if document_id:
                doc = (await db.execute(
                    select(Document).where(
                        Document.entity_id == entity_id,
                        Document.id == document_id,
                    ).limit(1)
                )).scalar_one_or_none()
            if doc:
                doc.source = "ai_generated"
                if user_id:
                    doc.created_by = user_id
                doc.metadata_ = merge_document_metadata(
                    doc.metadata_,
                    artifact={"role": "final", "storage_scope": "artifact"},
                    origin={
                        "workspace_id": workspace_id,
                        "task_id": task_id,
                        "agent_id": agent_id,
                        "conversation_id": conversation_id,
                        "user_id": user_id,
                        "run_id": job_id,
                        "tool_name": "generate_video",
                    },
                    generation={
                        "prompt": prompt,
                        "model": model,
                        "job_id": job_id,
                        "params": {
                            "duration": duration,
                            "resolution": resolution,
                        },
                    },
                )
                await db.commit()
        if not sync.synced:
            logger.warning("Video job %s doc registration skipped: %s", job_id, sync.reason)
    except Exception:
        logger.warning("Video job %s doc registration failed", job_id, exc_info=True)

    try:
        estimate = _estimated_video_usage(
            model, duration, resolution,
            with_audio=with_audio, has_video_input=has_video_input,
        )
    except Exception:
        logger.warning("Video job %s price estimate failed", job_id, exc_info=True)
        estimate = {"cost_usd": None, "credits": 0, "completion_tokens": 0, "pricing_source": "unknown"}

    return {
        "result_url": local_url,
        "document_id": document_id,
        "source_url": video_url,
        "file_size": len(video_bytes),
        "duration_seconds": duration,
        **estimate,
    }


def _estimated_video_usage(
    model: str,
    duration: float,
    resolution: str,
    *,
    with_audio: bool = False,
    has_video_input: bool = False,
) -> dict[str, Any]:
    """Price-table estimate of a clip (no gateway usage).

    A model the table does not price gets no cost and no credits, and is flagged
    ``unpriced``: a guessed price would look like a real charge.
    """
    from packages.core.services.billing_service import estimate_video_cost, video_to_credits
    from packages.core.services.model_pricing_gateway import video_is_priced, video_output_tokens

    if not video_is_priced(model):
        return {"cost_usd": None, "credits": 0, "completion_tokens": 0, "pricing_source": "unpriced"}
    return {
        "cost_usd": estimate_video_cost(
            model, duration, resolution,
            with_audio=with_audio, has_video_input=has_video_input,
        ),
        "credits": video_to_credits(
            model, duration, resolution,
            with_audio=with_audio, has_video_input=has_video_input,
        ),
        "completion_tokens": video_output_tokens(model, duration, resolution),
        "pricing_source": "estimated",
    }


async def _poll_video_generation(
    poll_url: str,
    headers: dict,
    *,
    timeout: float = 300.0,
    base_url: str | None = None,
) -> str:
    """Poll OpenRouter video generation URL until the video is ready."""
    poll_url = _openrouter_api_url(poll_url, base_url)
    deadline = time.monotonic() + timeout
    poll_interval = 5.0

    logger.info("Polling video generation at %s (timeout=%ss)", poll_url, timeout)

    async with httpx.AsyncClient(timeout=30.0) as client:
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            poll_interval = min(poll_interval * 1.2, 15.0)

            try:
                resp = await client.get(poll_url, headers=headers)
                data = resp.json()
            except Exception as exc:
                logger.debug("Poll error: %s", exc)
                continue

            status = str(
                data.get("status")
                or (data.get("data") or {}).get("status")
                or (data.get("result") or {}).get("status")
                or ""
            ).lower()
            logger.debug("Poll status=%s, keys=%s", status, list(data.keys()))

            if coerce_provider_media_status(status) == MediaJobStatus.COMPLETED:
                # OpenRouter returns video URL in unsigned_urls array
                unsigned = data.get("unsigned_urls") or []
                return (
                    (unsigned[0] if unsigned else "")
                    or data.get("url")
                    or data.get("video_url")
                    or (data.get("output", {}) or {}).get("url")
                    or _extract_video_url(data)
                    or _openrouter_video_content_url(data, poll_url, base_url)
                    or ""
                )
            elif coerce_provider_media_status(status) == MediaJobStatus.FAILED:
                raise RuntimeError(f"Video generation failed: {_provider_error_message(data)}")
            # else: pending/processing — keep polling

    raise ProviderPollTimeout(f"Video generation still pending after {timeout}s")


def _safe_entity_rel_path(path: str) -> str | None:
    rel_path = unquote((path or "").replace("\\", "/")).strip().lstrip("/")
    if not rel_path:
        return None
    rel_path = os.path.normpath(rel_path).replace("\\", "/")
    if rel_path in {"", "."} or rel_path == ".." or rel_path.startswith("../"):
        return None
    return rel_path


def _entity_rel_path_from_reference(value: str, entity_id: str, entity_root: str) -> str | None:
    parsed = urlsplit(value)
    path = parsed.path if parsed.scheme else value

    if path.startswith("/api/v1/fs/public/"):
        # Manor-generated public URLs are short-lived provider URLs, not the
        # canonical file reference. If one is passed back into a later media
        # call, decode it and mint a fresh URL instead of forwarding an
        # expiring/expired token to the provider.
        parts = path.split("/", 5)
        token_part = parts[5] if len(parts) >= 6 else ""
        token = token_part.split("/", 1)[0]
        if not token:
            return None
        try:
            from packages.core.services.file_access_tokens import verify_file_access_token

            payload = verify_file_access_token(token)
        except Exception:
            payload = None
        if payload and payload.get("conversation_id"):
            # A scoped attachment capability must keep its original actor,
            # content digest and expiry; never remint it as a legacy media URL.
            return None
        if payload and payload.get("entity_id") == entity_id:
            return _safe_entity_rel_path(str(payload.get("path") or ""))
        return None

    file_ref = parse_file_reference(value)
    if file_ref is not None and file_ref.entity_id:
        if file_ref.entity_id != entity_id:
            logger.warning("Entity mismatch for local media URL conversion: %s", value)
            return None
        return file_ref.fs_path or None
    if _looks_like_entity_fs_reference(value):
        return None  # an fs URL without an entity path

    if parsed.scheme:
        return None

    # Agents sometimes pass Knowledge-relative paths directly, e.g.
    # 猫咪打工人动漫/images/场景.png. Treat them as entity-scoped file paths.
    if os.path.isabs(value):
        try:
            full_path = os.path.realpath(value)
            root = os.path.realpath(entity_root)
            if os.path.commonpath([root, full_path]) != root:
                logger.warning("Rejected local media path outside entity root: %s", value)
                return None
            return _safe_entity_rel_path(os.path.relpath(full_path, root))
        except ValueError:
            return None
    return _safe_entity_rel_path(value)


def _looks_like_entity_fs_reference(value: str) -> bool:
    parsed = urlsplit(value)
    path = parsed.path if parsed.scheme else value
    return path.startswith("/api/v1/fs/") and not path.startswith("/api/v1/fs/public/")


def _invalid_entity_fs_reference_message(value: str, entity_id: str) -> str:
    parsed = urlsplit(value)
    path = parsed.path if parsed.scheme else value
    file_ref = parse_file_reference(value)
    if file_ref is None or not file_ref.entity_id:
        return (
            "Invalid Manor media reference. `/api/v1/fs/...` URLs must include "
            "the entity id and path: "
            f"`{entity_fs_open_url(entity_id, 'path/to/file.png')}`. "
            "Use a plain Knowledge-relative path such as `project/storyboards/frame.png` "
            "when the entity id is not available."
        )
    return (
        "Invalid Manor media reference. The entity segment in "
        f"`{path}` is `{file_ref.entity_id}`, but this job belongs to `{entity_id}`. "
        "Use the plain Knowledge-relative path or a URL generated by Manor."
    )


def _provider_safe_reference_filename(rel_path: str) -> str:
    """Give provider-facing signed URLs a media extension for strict validators."""
    ext = os.path.splitext(rel_path)[1].lower()
    if ext == ".jpeg":
        ext = ".jpg"
    allowed = {
        ".jpg", ".png", ".webp",
        ".mp4", ".mov", ".webm",
        ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus",
    }
    if ext not in allowed:
        ext = ".png"
    return f"reference{ext}"


def _media_reference_ext(path: str = "", mime_type: str = "") -> str:
    ext = os.path.splitext(path or "")[1].lower()
    if ext == ".jpeg":
        ext = ".jpg"
    allowed = {
        ".jpg", ".png", ".webp",
        ".mp4", ".mov", ".webm",
        ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus",
    }
    if ext in allowed:
        return ext
    mime_ext = mimetypes.guess_extension((mime_type or "").split(";", 1)[0].strip())
    if mime_ext == ".jpeg":
        mime_ext = ".jpg"
    return mime_ext if mime_ext in allowed else ".png"


def _is_video_reference_path(path: str) -> bool:
    ref_path = (urlsplit(path).path if "://" in path else path) or ""
    return os.path.splitext(ref_path)[1].lower() in VIDEO_REFERENCE_EXTENSIONS


def _video_reference_duration_seconds(path: str) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        logger.warning("ffprobe is unavailable; skipping Seedance reference video duration check")
        return None
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nokey=1:noprint_wrappers=1",
                path,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ffprobe failed for Seedance reference video %s: %s", path, exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "ffprobe returned %d for Seedance reference video %s: %s",
            result.returncode,
            path,
            (result.stderr or "").strip()[:300],
        )
        return None
    try:
        return float((result.stdout or "").strip().splitlines()[0])
    except (IndexError, TypeError, ValueError):
        logger.warning("ffprobe returned an invalid duration for Seedance reference video %s", path)
        return None


def _trim_local_reference_video(
    source_abs: str,
    target_abs: str,
    *,
    target_seconds: float = VIDEO_REFERENCE_TRIM_SECONDS,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to trim Seedance reference videos")

    os.makedirs(os.path.dirname(target_abs), exist_ok=True)
    root, ext = os.path.splitext(target_abs)
    ext = ext.lower() if ext.lower() in VIDEO_REFERENCE_EXTENSIONS else ".mp4"
    tmp_abs = f"{root}.trim-{os.getpid()}-{int(time.time() * 1000)}{ext}"
    args = [
        ffmpeg,
        "-y",
        "-i",
        source_abs,
        "-t",
        f"{target_seconds:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
    ]
    if ext in {".mp4", ".mov"}:
        args.extend([
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
        ])
    else:
        args.extend(["-c", "copy"])
    args.append(tmp_abs)

    try:
        result = subprocess.run(
            args,
            capture_output=True,
            check=False,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "ffmpeg failed").strip()[:500])
        if not os.path.isfile(tmp_abs) or os.path.getsize(tmp_abs) <= 0:
            raise RuntimeError("ffmpeg produced an empty reference video")
        os.replace(tmp_abs, target_abs)
    finally:
        try:
            if os.path.exists(tmp_abs):
                os.unlink(tmp_abs)
        except OSError:
            logger.debug("Failed to clean temporary Seedance reference trim file %s", tmp_abs, exc_info=True)


def _copy_or_trim_video_reference(
    *,
    entity_id: str,
    target_rel: str,
    target_abs: str,
    source_abs: str,
    source_label: str,
    copy_entity_file_atomic,
    max_seconds: float = VIDEO_REFERENCE_MAX_SECONDS,
) -> str:
    duration = _video_reference_duration_seconds(source_abs)
    if duration is None or duration <= max_seconds:
        return copy_entity_file_atomic(
            entity_id,
            target_rel,
            source_abs,
            expected_size=os.path.getsize(source_abs),
            allow_empty=False,
        )

    try:
        _trim_local_reference_video(
            source_abs,
            target_abs,
            target_seconds=max_seconds - 0.1,
        )
    except Exception as exc:
        raise ValueError(
            f"Seedance reference video `{source_label}` is {duration:.2f}s, "
            f"but reference videos must be <= {max_seconds:g}s. "
            f"Automatic trim failed: {exc}"
        ) from exc

    trimmed_duration = _video_reference_duration_seconds(target_abs)
    if trimmed_duration is not None and trimmed_duration > max_seconds:
        raise ValueError(
            f"Seedance reference video `{source_label}` is {trimmed_duration:.2f}s after trimming; "
            f"trim it below {max_seconds:g}s before generating."
        )
    logger.info(
        "Trimmed Seedance reference video %s from %.2fs to %s",
        source_label,
        duration,
        f"{trimmed_duration:.2f}s" if trimmed_duration is not None else f"{max_seconds - 0.1:.2f}s",
    )
    return target_abs


def _decode_image_data_uri(value: str) -> tuple[bytes, str] | None:
    if not value.startswith("data:image/"):
        return None
    try:
        header, encoded = value.split(",", 1)
    except ValueError:
        return None
    if ";base64" not in header:
        return None
    mime_type = header[5:].split(";", 1)[0] or "image/png"
    return base64.b64decode(encoded), mime_type


def _snapshot_one_video_reference(value: str, entity_id: str, job_id: str, slot: str, index: int, *, max_video_seconds: float = VIDEO_REFERENCE_MAX_SECONDS) -> str:
    """Copy transient/local reference media into a job-owned hidden path.

    Providers fetch references after the tool has returned a pending job. If a
    reference points at ``uploads/chat`` or a short-lived Manor signed URL, the
    original file may disappear or the token may expire before Seedance reads
    it. Snapshotting creates a stable per-job source that can be re-signed by
    the worker right before provider submission.
    """
    from packages.core.services.entity_fs import copy_entity_file_atomic, get_entity_root, write_entity_file_atomic

    raw = str(value or "").strip()
    if not raw:
        return raw

    entity_root = get_entity_root(entity_id)
    data_uri = _decode_image_data_uri(raw)
    rel_path = _entity_rel_path_from_reference(raw, entity_id, entity_root)
    if not data_uri and not rel_path:
        if _looks_like_entity_fs_reference(raw):
            raise ValueError(_invalid_entity_fs_reference_message(raw, entity_id))
        return raw

    safe_slot = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in slot) or "reference"
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:10]

    if data_uri:
        image_bytes, mime_type = data_uri
        ext = _media_reference_ext(mime_type=mime_type)
        target_rel = f"uploads/media-references/{job_id}/{index:02d}-{safe_slot}-{digest}{ext}"
        write_entity_file_atomic(
            entity_id,
            target_rel,
            image_bytes,
            expected_size=len(image_bytes),
            allow_empty=False,
        )
        return entity_fs_open_url(entity_id, target_rel)

    assert rel_path is not None
    source_abs = os.path.realpath(os.path.join(entity_root, rel_path))
    root_abs = os.path.realpath(entity_root)
    try:
        if os.path.commonpath([root_abs, source_abs]) != root_abs:
            raise ValueError
    except ValueError:
        raise FileNotFoundError(f"Media reference is outside the entity filesystem: {raw}")
    if not os.path.isfile(source_abs):
        raise FileNotFoundError(f"Media reference not found: {rel_path}")

    ext = _media_reference_ext(rel_path)
    target_rel = f"uploads/media-references/{job_id}/{index:02d}-{safe_slot}-{digest}{ext}"
    target_abs = os.path.join(entity_root, target_rel)
    if os.path.realpath(target_abs) != source_abs:
        if _is_video_reference_path(rel_path):
            _copy_or_trim_video_reference(
                entity_id=entity_id,
                target_rel=target_rel,
                target_abs=target_abs,
                source_abs=source_abs,
                source_label=rel_path,
                copy_entity_file_atomic=copy_entity_file_atomic,
                max_seconds=max_video_seconds,
            )
        else:
            copy_entity_file_atomic(
                entity_id,
                target_rel,
                source_abs,
                expected_size=os.path.getsize(source_abs),
                allow_empty=False,
            )
    return entity_fs_open_url(entity_id, target_rel)


def snapshot_video_reference_urls(
    *,
    entity_id: str,
    job_id: str,
    first_frame_url: str = "",
    last_frame_url: str = "",
    reference_urls: list[str] | None = None,
    reference_video_urls: list[str] | None = None,
    audio_reference_urls: list[str] | None = None,
    model: str = "",
) -> dict[str, Any]:
    """Return video reference params with local inputs persisted per job."""
    from packages.core.constants.models import video_model_capabilities

    capabilities = video_model_capabilities(model or "bytedance/seedance-2.0")
    max_video_seconds = 30.0 if model == "bytedance/seedance-2.5" else VIDEO_REFERENCE_MAX_SECONDS
    refs = list(reference_urls or [])
    video_refs = list(reference_video_urls or [])
    audio_refs = list(audio_reference_urls or [])
    out_refs: list[str] = []
    out_video_refs: list[str] = []
    out_audio_refs: list[str] = []
    slot_index = 0
    first = first_frame_url
    if first:
        first = _snapshot_one_video_reference(first, entity_id, job_id, "first-frame", slot_index)
        slot_index += 1
    last = last_frame_url
    if last:
        last = _snapshot_one_video_reference(last, entity_id, job_id, "last-frame", slot_index)
        slot_index += 1
    for idx, ref in enumerate(refs[:capabilities["max_reference_images"]]):
        out_refs.append(_snapshot_one_video_reference(ref, entity_id, job_id, f"reference-{idx + 1}", slot_index))
        slot_index += 1
    for idx, ref in enumerate(video_refs[:capabilities["max_reference_videos"]]):
        out_video_refs.append(_snapshot_one_video_reference(ref, entity_id, job_id, f"reference-video-{idx + 1}", slot_index, max_video_seconds=max_video_seconds))
        slot_index += 1
    for idx, ref in enumerate(audio_refs[:capabilities["max_audio_references"]]):
        out_audio_refs.append(_snapshot_one_video_reference(ref, entity_id, job_id, f"reference-audio-{idx + 1}", slot_index))
        slot_index += 1
    return {
        "first_frame_url": first,
        "last_frame_url": last,
        "reference_urls": out_refs,
        "reference_video_urls": out_video_refs,
        "audio_reference_urls": out_audio_refs,
    }


def _should_preflight_public_media_url(public_base: str) -> bool:
    if not MEDIA_REFERENCE_URL_PREFLIGHT_ENABLED:
        return False
    host = (urlsplit(public_base).hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".test"):
        return False
    return True


async def _preflight_public_media_url(url: str) -> tuple[bool, str]:
    timeout = httpx.Timeout(
        connect=min(MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS, 5.0),
        read=MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS,
        write=MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS,
        pool=MEDIA_REFERENCE_URL_PREFLIGHT_TIMEOUT_SECONDS,
    )
    last_reason = ""
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            for attempt in range(MEDIA_REFERENCE_URL_PREFLIGHT_ATTEMPTS):
                should_retry = False
                try:
                    resp = await client.head(url)
                    if resp.status_code == 405:
                        resp = await client.get(url, headers={"Range": "bytes=0-0"})
                    if 200 <= resp.status_code < 300:
                        return True, ""
                    body = ""
                    if resp.request.method != "HEAD":
                        body = resp.text[:200]
                    last_reason = f"HTTP {resp.status_code}{': ' + body if body else ''}"
                    should_retry = resp.status_code in _MEDIA_REFERENCE_URL_TRANSIENT_STATUSES
                except Exception as exc:  # noqa: BLE001 - surfaced as a structured preflight reason
                    last_reason = str(exc)
                    should_retry = True

                if not should_retry or attempt + 1 >= MEDIA_REFERENCE_URL_PREFLIGHT_ATTEMPTS:
                    break
                delay = min(
                    MEDIA_REFERENCE_URL_PREFLIGHT_RETRY_DELAY_SECONDS * (2 ** attempt),
                    5.0,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        return False, last_reason or "preflight failed"
    except Exception as exc:
        return False, str(exc)


async def _ensure_public_url(
    url: str,
    entity_id: str,
    *,
    allow_data_uri: bool = True,
    public_base_url: str | None = None,
    expires_in_seconds: int = 900,
) -> str:
    """Convert local /api/v1/fs/... URLs into provider-readable media URLs.

    In production, providers should receive a short-lived HTTPS URL they can
    fetch without Manor auth. Some provider routes accept data URIs, so callers
    may allow a data URI fallback for local/dev. Media-generation reference
    images are URL-only and call this with ``allow_data_uri=False``.
    """
    from packages.core.services.entity_fs import get_entity_root
    from packages.core.config import get_settings
    entity_root = get_entity_root(entity_id)
    value = str(url or "").strip()
    if value.startswith("data:image/"):
        if allow_data_uri:
            return value
        raise RuntimeError(
            "Media references must be provider-readable HTTPS URLs. "
            "Inline data URIs must be saved to the workspace filesystem before video generation."
        )
    rel_path = _entity_rel_path_from_reference(value, entity_id, entity_root)
    if not rel_path and _looks_like_entity_fs_reference(value):
        raise RuntimeError(_invalid_entity_fs_reference_message(value, entity_id))
    if not rel_path:
        return url

    job_public_base = (public_base_url or "").rstrip("/")
    settings_public_base = (get_settings().PUBLIC_BASE_URL or "").rstrip("/")
    public_base = job_public_base if job_public_base.startswith("https://") else settings_public_base
    if public_base.startswith("https://"):
        from packages.core.services.file_access_tokens import create_file_access_token

        token = create_file_access_token(
            entity_id=entity_id,
            rel_path=rel_path,
            expires_in_seconds=expires_in_seconds,
        )
        filename = quote(_provider_safe_reference_filename(rel_path), safe="")
        signed_url = f"{public_base}/api/v1/fs/public/{token}/{filename}"
        if _should_preflight_public_media_url(public_base):
            ok, reason = await _preflight_public_media_url(signed_url)
            if not ok:
                raise RuntimeError(
                    "Media reference is not fetchable through the signed public URL "
                    f"(path={rel_path}, reason={reason})."
                )
        return signed_url

    full_path = os.path.join(entity_root, rel_path)
    if not os.path.isfile(full_path):
        logger.warning("Local file not found for URL conversion: %s", full_path)
        return url

    if not allow_data_uri:
        raise RuntimeError(
            "Media references require a provider-readable HTTPS URL. "
            "Set PUBLIC_BASE_URL to an externally reachable HTTPS base URL so "
            "Manor can create /api/v1/fs/public/{token} signed media URLs."
        )

    mime_type = mimetypes.guess_type(full_path)[0] or "image/png"
    with open(full_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime_type};base64,{b64}"


async def _ensure_inline_data_url(
    url: str,
    entity_id: str,
    *,
    max_bytes: int,
) -> str:
    """Encode an entity-local media reference for adapters that accept inline data."""
    from packages.core.services.entity_fs import get_entity_root

    value = str(url or "").strip()
    if value.startswith("data:"):
        parsed = _decode_image_data_uri(value)
        if parsed is None:
            return value
        return _inline_image_data_url_with_limit(*parsed, max_bytes=max_bytes)

    entity_root = get_entity_root(entity_id)
    rel_path = _entity_rel_path_from_reference(value, entity_id, entity_root)
    if not rel_path and _looks_like_entity_fs_reference(value):
        raise RuntimeError(_invalid_entity_fs_reference_message(value, entity_id))
    if not rel_path:
        return value

    full_path = os.path.join(entity_root, rel_path)
    if not os.path.isfile(full_path):
        raise RuntimeError(f"Local media reference does not exist: {rel_path}")
    size = os.path.getsize(full_path)
    mime_type = mimetypes.guess_type(full_path)[0] or "application/octet-stream"
    with open(full_path, "rb") as f:
        content = f.read()
    if size <= max_bytes:
        encoded = base64.b64encode(content).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"
    if not mime_type.startswith("image/"):
        raise video_adapters.InlineMediaReferenceLimitError(
            f"Local media reference is {size} bytes, exceeding the inline limit of {max_bytes} bytes."
        )
    return _inline_image_data_url_with_limit(content, mime_type, max_bytes=max_bytes)


def _inline_image_data_url_with_limit(
    content: bytes,
    mime_type: str,
    *,
    max_bytes: int,
) -> str:
    """Keep inline image references below a provider payload limit."""
    if len(content) <= max_bytes:
        encoded = base64.b64encode(content).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    try:
        from PIL import Image, ImageOps
    except ImportError as exc:  # pragma: no cover - Pillow is a runtime dependency
        raise RuntimeError("Pillow is required to resize oversized inline image references.") from exc

    with Image.open(io.BytesIO(content)) as source:
        image = ImageOps.exif_transpose(source)
        if image.mode in {"RGBA", "LA"}:
            background = Image.new("RGB", image.size, "white")
            alpha = image.getchannel("A")
            background.paste(image.convert("RGB"), mask=alpha)
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")

        max_dimension = 1280
        if max(image.size) > max_dimension:
            scale = max_dimension / max(image.size)
            image = image.resize(
                (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                Image.Resampling.LANCZOS,
            )

        while True:
            for quality in (88, 78, 68, 58, 48):
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                compressed = output.getvalue()
                if len(compressed) <= max_bytes:
                    encoded = base64.b64encode(compressed).decode("ascii")
                    return f"data:image/jpeg;base64,{encoded}"
            if min(image.size) <= 256:
                break
            image = image.resize(
                (max(256, round(image.width * 0.75)), max(256, round(image.height * 0.75))),
                Image.Resampling.LANCZOS,
            )
    raise video_adapters.InlineMediaReferenceLimitError(
        f"Local image reference cannot be encoded below the inline limit of {max_bytes} bytes."
    )
