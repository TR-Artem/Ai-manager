"""Вебхуки внешних систем."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import get_db
from app.models import RawEvent
from app.models.enums import EventStatus, OutboxStatus
from app.schemas.webhook import WazzupEvent
from app.services.audit import record_audit
from app.worker.tasks import dispatch_outbox

logger = logging.getLogger("app.webhooks")

webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"error": {"code": code, "message": message}}
    )


def _verify_signature(raw_body: bytes, provided_signature: str | None) -> bool:
    if not provided_signature:
        return False
    expected = hmac.new(
        settings.WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, provided_signature.strip())


def _schedule_dispatch() -> None:
    """Best-effort уведомить воркер о новом outbox-сообщении."""
    try:
        dispatch_outbox.delay()
    except Exception as exc:  # noqa: BLE001 — недоступность broker не должна ломать вебхук
        logger.warning("Не удалось поставить dispatch_outbox в очередь: %s", exc)


@webhook_router.post("/wazzup")
async def wazzup_webhook(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    raw_body = await request.body()
    signature = request.headers.get("X-Webhook-Signature")
    if not _verify_signature(raw_body, signature):
        logger.warning("Отклонён вебхук Wazzup: неверная подпись")
        return _error_response(401, "invalid_signature", "Неверная или отсутствующая подпись")

    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _error_response(422, "validation_error", "Некорректный JSON в теле запроса")

    try:
        event = WazzupEvent.model_validate(payload)
    except ValidationError as exc:
        logger.info("Вебхук Wazzup не прошёл валидацию: %s", exc.errors()[:1])
        return _error_response(422, "validation_error", "Ошибка валидации события Wazzup")

    idempotency_key = f"{event.channel.value}:{event.chat_id}:{event.message_id}"
    now = datetime.now(UTC)
    raw_payload: dict[str, Any] = payload if isinstance(payload, dict) else {}

    raw_event = RawEvent(
        idempotency_key=idempotency_key,
        channel=event.channel,
        external_event_id=event.event_id,
        external_chat_id=event.chat_id,
        external_message_id=event.message_id,
        payload=raw_payload,
        status=EventStatus.received,
    )
    try:
        db.add(raw_event)
        db.flush()
        from app.models import OutboxMessage

        db.add(
            OutboxMessage(
                topic="raw_event.process",
                aggregate_type="raw_event",
                aggregate_id=raw_event.id,
                idempotency_key=f"raw_event:{raw_event.id}:process",
                payload={"raw_event_id": str(raw_event.id)},
                status=OutboxStatus.pending,
                attempts=0,
                next_attempt_at=now,
            )
        )
        record_audit(
            db,
            "webhook_accepted",
            entity_type="raw_event",
            entity_id=str(raw_event.id),
            details={
                "event_id": event.event_id,
                "channel": event.channel.value,
                "chat_id": event.chat_id,
                "message_id": event.message_id,
            },
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(RawEvent).where(RawEvent.idempotency_key == idempotency_key))
        if existing is None:
            logger.exception("IntegrityError при приёме вебхука, но дубль не найден")
            return _error_response(500, "internal_error", "Внутренняя ошибка сервера")
        record_audit(
            db,
            "webhook_duplicate",
            entity_type="raw_event",
            entity_id=str(existing.id),
            details={
                "event_id": event.event_id,
                "channel": event.channel.value,
                "chat_id": event.chat_id,
                "message_id": event.message_id,
            },
        )
        db.commit()
        logger.info("Дубликат вебхука Wazzup: %s", idempotency_key)
        return JSONResponse(
            status_code=200,
            content={
                "status": "duplicate",
                "raw_event_id": str(existing.id),
                "message_id": existing.external_message_id or event.message_id,
            },
        )

    _schedule_dispatch()
    logger.info(
        "Вебхук Wazzup принят: raw_event=%s channel=%s chat_id=%s message_id=%s",
        raw_event.id,
        event.channel.value,
        event.chat_id,
        event.message_id,
    )
    return JSONResponse(
        status_code=202,
        content={
            "status": "accepted",
            "raw_event_id": str(raw_event.id),
            "message_id": event.message_id,
        },
    )
