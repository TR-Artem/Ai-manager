"""Celery-задачи фоновой обработки: outbox, recovery и ping."""

from __future__ import annotations

import logging
import uuid

from app.core.config import settings
from app.db.session import SessionLocal
from app.services.outbox import (
    claim_pending,
    recover_stuck,
)
from app.services.outbox import process_outbox_item as process_outbox_item_service
from app.worker.celery_app import celery_app

logger = logging.getLogger("app.worker.tasks")


@celery_app.task(name="app.worker.tasks.ping")
def ping() -> str:
    """Проверка, что воркер жив и принимает задачи."""
    return "pong"


@celery_app.task(name="app.worker.tasks.dispatch_outbox")
def dispatch_outbox() -> int:
    """Забрать due-элементы outbox и поставить обработку каждого в очередь."""
    with SessionLocal() as db:
        ids = claim_pending(db, settings.OUTBOX_DISPATCH_BATCH_SIZE)
    for outbox_id in ids:
        process_outbox_item.delay(str(outbox_id))
    if ids:
        logger.info("dispatch_outbox поставил в очередь %s элемент(ов)", len(ids))
    return len(ids)


@celery_app.task(name="app.worker.tasks.process_outbox_item")
def process_outbox_item(outbox_id: str) -> None:
    """Обработать один элемент outbox (retry/backoff/dead — внутри сервиса)."""
    try:
        item_uuid = uuid.UUID(str(outbox_id))
    except (ValueError, TypeError):
        logger.warning("Некорректный outbox_id в задаче: %r", outbox_id)
        return
    with SessionLocal() as db:
        process_outbox_item_service(db, item_uuid)


@celery_app.task(name="app.worker.tasks.recover_stuck_outbox")
def recover_stuck_outbox() -> int:
    """Вернуть в pending элементы outbox с истёкшим lease."""
    with SessionLocal() as db:
        recovered = recover_stuck(db, settings.OUTBOX_LEASE_SECONDS)
    return recovered


@celery_app.task(name="app.worker.tasks.run_sla_and_sync")
def run_sla_and_sync() -> dict[str, int]:
    """Синхронизировать задачи Bitrix24, проверить SLA, напоминания и эскалации."""
    from app.services.sla import run_sla_and_sync as run_sla_and_sync_service

    with SessionLocal() as db:
        counters = run_sla_and_sync_service(db)
    logger.info("run_sla_and_sync завершён: %s", counters)
    return counters
