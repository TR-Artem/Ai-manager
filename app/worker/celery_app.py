"""Celery-приложение (broker/backend — Redis) и beat schedule."""

from __future__ import annotations

from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "ai_manager",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.worker.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Europe/Moscow",
    enable_utc=True,
    task_track_started=True,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "dispatch-outbox": {
            "task": "app.worker.tasks.dispatch_outbox",
            "schedule": 2.0,
        },
        "recover-stuck-outbox": {
            "task": "app.worker.tasks.recover_stuck_outbox",
            "schedule": settings.OUTBOX_RECOVERY_INTERVAL_SECONDS,
        },
        "sla-and-sync": {
            "task": "app.worker.tasks.run_sla_and_sync",
            "schedule": float(settings.SLA_CHECK_INTERVAL_SECONDS),
        },
    },
)
