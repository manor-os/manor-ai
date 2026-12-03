"""A bounded outbox dispatcher; configuration work runs outside the control queue."""
from datetime import timedelta
import logging

from sqlalchemy import select

from packages.core.celery_app import celery_app
from packages.core.database import async_session
from packages.core.models.client_delivery import DeliverySyncUpdate
from packages.core.services.delivery_auto_sync import now, process_delivery
from packages.core.tasks._runtime import run_in_worker

logger = logging.getLogger(__name__)


async def dispatch_updates():
    async with async_session() as db:
        events = (await db.scalars(select(DeliverySyncUpdate).where(
            DeliverySyncUpdate.next_attempt_at <= now(),
        ).order_by(DeliverySyncUpdate.next_attempt_at, DeliverySyncUpdate.id)
          .limit(50).with_for_update(skip_locked=True))).all()
        delivery_ids = {event.delivery_id for event in events}
        for event in events:
            # Dispatch lease, not application success. A lost broker message or
            # killed worker becomes eligible again without user intervention.
            event.next_attempt_at = now() + timedelta(minutes=5)
        await db.commit()
    for delivery_id in delivery_ids:
        try:
            apply_delivery_update.delay(delivery_id)
        except Exception:
            logger.exception("Delivery dispatch failed; outbox will recover %s", delivery_id)
    return len(delivery_ids)


async def apply_update(delivery_id):
    async with async_session() as db:
        await process_delivery(db, delivery_id)
        await db.commit()


@celery_app.task(name="delivery.sync_sweep", ignore_result=True)
def delivery_sync_sweep():
    run_in_worker(dispatch_updates())


@celery_app.task(name="delivery.apply_update", ignore_result=True, soft_time_limit=150, time_limit=180)
def apply_delivery_update(delivery_id):
    run_in_worker(apply_update(delivery_id))
