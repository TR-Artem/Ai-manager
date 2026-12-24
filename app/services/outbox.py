"""Надёжная очередь outbox: claim, обработка, retry/backoff, dead и recovery."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    Case,
    CaseMessage,
    Chat,
    InboundMessage,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
    RawEvent,
)
from app.models.enums import (
    CaseStatus,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageDirection,
    OutboxStatus,
)
from app.services.audit import record_audit
from app.services.bitrix_client import BitrixPermanentError
from app.services.classifier.llm import LLMPermanentError
from app.services.wazzup_client import WazzupPermanentError

logger = logging.getLogger("app.outbox")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def enqueue_outbox(
    db: Session,
    *,
    topic: str,
    aggregate_type: str | None,
    aggregate_id: uuid.UUID | None,
    idempotency_key: str,
    payload: dict[str, Any],
    next_attempt_at: datetime | None = None,
) -> OutboxMessage:
    """Идемпотентно добавить сообщение в outbox (без commit)."""
    existing = db.scalar(
        select(OutboxMessage).where(OutboxMessage.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return existing
    item = OutboxMessage(
        topic=topic,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        idempotency_key=idempotency_key,
        payload=payload,
        status=OutboxStatus.pending,
        attempts=0,
        next_attempt_at=next_attempt_at or _utcnow(),
    )
    db.add(item)
    db.flush()
    return item


def claim_pending(db: Session, limit: int | None = None) -> list[uuid.UUID]:
    """Забрать пачку due-сообщений outbox в обработку (lease через next_attempt_at)."""
    batch_size = limit if limit is not None else settings.OUTBOX_DISPATCH_BATCH_SIZE
    if batch_size <= 0:
        return []
    now = _utcnow()
    stmt = (
        select(OutboxMessage.id)
        .where(
            OutboxMessage.status == OutboxStatus.pending,
            OutboxMessage.next_attempt_at <= now,
        )
        .order_by(
            OutboxMessage.next_attempt_at,
            OutboxMessage.created_at,
            OutboxMessage.id,
        )
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    ids = list(db.scalars(stmt).all())
    if not ids:
        db.commit()
        return []
    lease_until = now + timedelta(seconds=settings.OUTBOX_LEASE_SECONDS)
    for outbox_id in ids:
        item = db.get(OutboxMessage, outbox_id)
        if item is None or item.status != OutboxStatus.pending:
            continue
        item.status = OutboxStatus.processing
        item.attempts = (item.attempts or 0) + 1
        item.next_attempt_at = lease_until
    db.commit()
    logger.info("Claimed %s outbox item(s)", len(ids))
    return ids


def _run_handler(db: Session, topic: str, payload: dict[str, Any]) -> None:
    if topic == "raw_event.process":
        from app.services.ingestion import process_raw_event

        raw_event_id = payload.get("raw_event_id")
        if not raw_event_id:
            raise ValueError("В payload raw_event.process отсутствует raw_event_id")
        process_raw_event(db, raw_event_id)
        return
    if topic == "inbound_message.classify":
        from app.services.classifier.service import classify_inbound_message

        inbound_message_id = payload.get("inbound_message_id")
        if not inbound_message_id:
            raise ValueError("В payload inbound_message.classify отсутствует inbound_message_id")
        classify_inbound_message(db, inbound_message_id)
        return
    if topic == "chat.group.flush":
        from app.services.grouping import flush_chat_group

        chat_id = payload.get("chat_id")
        if not chat_id:
            raise ValueError("В payload chat.group.flush отсутствует chat_id")
        flush_chat_group(db, chat_id)
        return
    if topic == "case.dispatch":
        from app.services.dispatch import dispatch_case

        case_id = payload.get("case_id")
        if not case_id:
            raise ValueError("В payload case.dispatch отсутствует case_id")
        dispatch_case(
            db,
            case_id,
            force_action=payload.get("force_action"),
            assignee_override=payload.get("assignee_override"),
            manual_review_id=payload.get("manual_review_id"),
        )
        return
    if topic == "outbound.send":
        from app.services.outbound import send_outbound_message

        outbound_message_id = payload.get("outbound_message_id")
        if not outbound_message_id:
            raise ValueError("В payload outbound.send отсутствует outbound_message_id")
        send_outbound_message(db, outbound_message_id)
        return
    raise ValueError(f"Неизвестный topic outbox: {topic}")


def _short_summary(text: str | None) -> str:
    normalized = " ".join((text or "").split())
    if not normalized:
        return "Обращение клиента (ошибка интеграции)"
    return normalized[:200]


def _error_text(exc: Exception) -> str:
    message = str(exc)
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _ensure_integration_manual_review(
    db: Session,
    *,
    raw_event_id: uuid.UUID | None,
    case_id: uuid.UUID | None,
    outbox: OutboxMessage,
    error_text: str,
) -> ManualReviewItem | None:
    if raw_event_id is not None:
        existing = db.scalar(
            select(ManualReviewItem).where(
                ManualReviewItem.raw_event_id == raw_event_id,
                ManualReviewItem.reason == ManualReviewReason.integration_error,
            )
        )
        if existing is not None:
            return existing
    elif case_id is not None:
        existing = db.scalar(
            select(ManualReviewItem).where(
                ManualReviewItem.case_id == case_id,
                ManualReviewItem.reason == ManualReviewReason.integration_error,
            )
        )
        if existing is not None:
            return existing
    item = ManualReviewItem(
        case_id=case_id,
        raw_event_id=raw_event_id,
        reason=ManualReviewReason.integration_error,
        status=ManualReviewStatus.open,
        proposed_payload={
            "error": error_text,
            "topic": outbox.topic,
            "outbox_id": str(outbox.id),
        },
    )
    db.add(item)
    return item


def _dead_side_effects(db: Session, outbox: OutboxMessage, error_text: str) -> None:
    payload = outbox.payload or {}
    now = _utcnow()
    if outbox.topic == "raw_event.process":
        raw_event_uuid = _parse_uuid(payload.get("raw_event_id"))
        raw_event = db.get(RawEvent, raw_event_uuid) if raw_event_uuid is not None else None
        if raw_event is None:
            return
        raw_event.status = EventStatus.failed
        raw_event.error_message = error_text
        _ensure_integration_manual_review(
            db,
            raw_event_id=raw_event.id,
            case_id=None,
            outbox=outbox,
            error_text=error_text,
        )
        return

    if outbox.topic == "inbound_message.classify":
        message_uuid = _parse_uuid(payload.get("inbound_message_id"))
        message = db.get(InboundMessage, message_uuid) if message_uuid is not None else None
        if message is None:
            return
        case: Case | None = None
        if message.case_id is not None:
            case = db.get(Case, message.case_id)
        link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == message.id))
        if link is not None:
            case = case or db.get(Case, link.case_id)
        if case is None:
            chat = db.scalar(
                select(Chat).where(
                    Chat.channel == message.channel,
                    Chat.external_chat_id == message.external_chat_id,
                )
            )
            if chat is not None:
                case = Case(
                    company_id=chat.company_id,
                    chat_id=chat.id,
                    status=CaseStatus.error_manual_review,
                    first_message_at=message.sent_at or now,
                    summary=_short_summary(message.text),
                )
                db.add(case)
                db.flush()
        if case is not None:
            if link is None:
                db.add(CaseMessage(case_id=case.id, message_id=message.id))
            message.case_id = case.id
            db.flush()
        _ensure_integration_manual_review(
            db,
            raw_event_id=message.raw_event_id,
            case_id=case.id if case is not None else message.case_id,
            outbox=outbox,
            error_text=error_text,
        )
        return

    if outbox.topic == "case.dispatch":
        case_uuid = _parse_uuid(payload.get("case_id"))
        case = db.get(Case, case_uuid) if case_uuid is not None else None
        if case is None:
            return
        case.status = CaseStatus.error_manual_review
        _ensure_integration_manual_review(
            db,
            raw_event_id=None,
            case_id=case.id,
            outbox=outbox,
            error_text=error_text,
        )
        record_audit(
            db,
            "manual_review_created",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "reason": ManualReviewReason.integration_error.value,
                "topic": outbox.topic,
                "outbox_id": str(outbox.id),
            },
        )
        return

    if outbox.topic == "outbound.send":
        outbound_uuid = _parse_uuid(payload.get("outbound_message_id"))
        outbound = db.get(OutboundMessage, outbound_uuid) if outbound_uuid is not None else None
        if outbound is None:
            return
        outbound.status = "failed"
        outbound.error = error_text
        record_audit(
            db,
            "outbound_failed",
            entity_type="outbound_message",
            entity_id=str(outbound.id),
            details={
                "case_id": str(outbound.case_id) if outbound.case_id else None,
                "error": error_text,
                "idempotency_key": outbound.idempotency_key,
                "outbox_id": str(outbox.id),
            },
        )
        if outbound.case_id is not None:
            _ensure_integration_manual_review(
                db,
                raw_event_id=None,
                case_id=outbound.case_id,
                outbox=outbox,
                error_text=error_text,
            )
        return

    if outbox.topic == "chat.group.flush":
        chat_uuid = _parse_uuid(payload.get("chat_id"))
        chat = db.get(Chat, chat_uuid) if chat_uuid is not None else None
        if chat is None:
            return
        messages = list(
            db.scalars(
                select(InboundMessage)
                .where(
                    InboundMessage.channel == chat.channel,
                    InboundMessage.external_chat_id == chat.external_chat_id,
                    InboundMessage.direction == MessageDirection.inbound,
                    InboundMessage.message_type != "system",
                    InboundMessage.processing_status == "pending",
                    InboundMessage.case_id.is_(None),
                )
                .order_by(
                    InboundMessage.sent_at.asc().nullslast(),
                    InboundMessage.created_at.asc(),
                    InboundMessage.id,
                )
                .limit(20)
            ).all()
        )
        if not messages:
            return
        case: Case | None = None
        first_message = messages[0]
        if first_message.case_id is not None:
            case = db.get(Case, first_message.case_id)
        if case is None:
            link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == first_message.id))
            if link is not None:
                case = db.get(Case, link.case_id)
        if case is None:
            case = Case(
                company_id=chat.company_id,
                chat_id=chat.id,
                status=CaseStatus.error_manual_review,
                first_message_at=first_message.sent_at or now,
                summary=_short_summary(first_message.text),
            )
            db.add(case)
            db.flush()
        for message in messages:
            existing_link = db.scalar(
                select(CaseMessage).where(CaseMessage.message_id == message.id)
            )
            if existing_link is None:
                db.add(CaseMessage(case_id=case.id, message_id=message.id))
            message.case_id = case.id
            message.processing_status = "manual_review"
        db.flush()
        _ensure_integration_manual_review(
            db,
            raw_event_id=first_message.raw_event_id,
            case_id=case.id,
            outbox=outbox,
            error_text=error_text,
        )
        record_audit(
            db,
            "manual_review_created",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "reason": ManualReviewReason.integration_error.value,
                "topic": outbox.topic,
                "outbox_id": str(outbox.id),
                "message_ids": [str(message.id) for message in messages],
            },
        )


def process_outbox_item(db: Session, outbox_id: uuid.UUID | str) -> None:
    """Обработать один элемент outbox с атомарным успехом и retry/dead при ошибке."""
    item_uuid = _parse_uuid(outbox_id)
    if item_uuid is None:
        logger.warning("Некорректный outbox_id: %r", outbox_id)
        return
    outbox = db.get(OutboxMessage, item_uuid)
    if outbox is None:
        logger.warning("Outbox %s не найден", item_uuid)
        return
    if outbox.status != OutboxStatus.processing:
        logger.info("Outbox %s в статусе %s, пропускаю", outbox.id, outbox.status)
        return

    topic = outbox.topic
    payload = dict(outbox.payload or {})
    try:
        _run_handler(db, topic, payload)
        outbox.status = OutboxStatus.sent
        outbox.processed_at = _utcnow()
        outbox.last_error = None
        db.commit()
        logger.info("Outbox %s (%s) обработан успешно", item_uuid, topic)
    except Exception as exc:  # noqa: BLE001 — retry/dead по любой ошибке обработчика
        logger.warning("Outbox %s (%s) завершился ошибкой: %s", item_uuid, topic, exc)
        db.rollback()
        _handle_failure(db, item_uuid, exc)


def _handle_failure(db: Session, outbox_id: uuid.UUID, exc: Exception) -> None:
    outbox = db.get(OutboxMessage, outbox_id)
    if outbox is None:
        logger.error("Outbox %s исчез после rollback", outbox_id)
        return
    if outbox.status != OutboxStatus.processing:
        return

    error_text = _error_text(exc)
    now = _utcnow()
    from app.services.outbound import OutboundTemplateError

    permanent = isinstance(exc, (LLMPermanentError, BitrixPermanentError, WazzupPermanentError))
    attempts = outbox.attempts or 0
    template_error = isinstance(exc, OutboundTemplateError)
    if template_error:
        record_audit(
            db,
            "outbound_template_missing",
            entity_type="message_template",
            entity_id=exc.code,
            details={
                "code": exc.code,
                "topic": outbox.topic,
                "outbox_id": str(outbox.id),
                "error": error_text,
            },
        )
    if permanent or attempts >= outbox.max_attempts:
        outbox.status = OutboxStatus.dead
        outbox.last_error = error_text
        outbox.processed_at = now
        _dead_side_effects(db, outbox, error_text)
        record_audit(
            db,
            "outbox_dead",
            entity_type="outbox_message",
            entity_id=str(outbox.id),
            details={
                "topic": outbox.topic,
                "attempts": attempts,
                "max_attempts": outbox.max_attempts,
                "permanent": permanent,
                "error": error_text,
            },
        )
        db.commit()
        logger.error("Outbox %s переведён в dead: %s", outbox.id, error_text)
        return

    delay_seconds = min(
        settings.OUTBOX_BASE_BACKOFF_SECONDS * (2 ** (attempts - 1)),
        settings.OUTBOX_MAX_BACKOFF_SECONDS,
    )
    outbox.status = OutboxStatus.pending
    outbox.last_error = error_text
    outbox.next_attempt_at = now + timedelta(seconds=delay_seconds)
    if outbox.topic == "outbound.send":
        outbound_uuid = _parse_uuid((outbox.payload or {}).get("outbound_message_id"))
        outbound = db.get(OutboundMessage, outbound_uuid) if outbound_uuid is not None else None
        if outbound is not None and outbound.status != "sent":
            outbound.error = error_text
    record_audit(
        db,
        "outbox_retry_scheduled",
        entity_type="outbox_message",
        entity_id=str(outbox.id),
        details={
            "topic": outbox.topic,
            "attempts": attempts,
            "delay_seconds": delay_seconds,
            "error": error_text,
        },
    )
    db.commit()
    logger.info(
        "Outbox %s запланирован на повтор через %s сек (attempts=%s)",
        outbox.id,
        delay_seconds,
        attempts,
    )


def recover_stuck(db: Session, lease_seconds: int | None = None) -> int:
    """Вернуть в pending processing-элементы с истёкшим lease."""
    now = _utcnow()
    stuck = db.scalars(
        select(OutboxMessage).where(
            OutboxMessage.status == OutboxStatus.processing,
            OutboxMessage.next_attempt_at <= now,
        )
    ).all()
    for item in stuck:
        item.status = OutboxStatus.pending
        item.next_attempt_at = now
    db.commit()
    if stuck:
        logger.warning("Recovered %s stuck outbox item(s)", len(stuck))
    return len(stuck)
