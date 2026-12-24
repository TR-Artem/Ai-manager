"""Задачи Celery (этап 1 — только проверка работоспособности воркера)."""

from __future__ import annotations

from app.worker.celery_app import celery_app


@celery_app.task(name="app.worker.tasks.ping")
def ping() -> str:
    """Проверка, что воркер жив и принимает задачи."""
    return "pong"
