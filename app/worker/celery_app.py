"""Celery-приложение (broker/backend — Redis)."""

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
)
