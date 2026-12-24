"""Обработка сырых событий: нормализация, фильтрация, идентификация компании."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Chat, Company, InboundMessage, ManualReviewItem, RawEvent
from app.models.enums import EventStatus, ManualReviewReason, ManualReviewStatus
from app.schemas.webhook import WazzupEvent
from app.services.audit import record_audit

logger = logging.getLogger("app.ingestion")

TERMINAL_EVENT_STATUSES = {
    EventStatus.processed,
    EventStatus.manual_review,
    EventStatus.failed,
    EventStatus.duplicate,
}


def _ensure_manual_review(
    db: Session,
    *,
    raw_event: RawEvent,
    reason: ManualReviewReason,
    proposed_payload: dict[str, Any],
) -> ManualReviewItem:
    existing = db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.raw_event_id == raw_event.id,
            ManualReviewItem.reason == reason,
        )
    )
    if existing is not None:
        return existing
    item = ManualReviewItem(
        raw_event_id=raw_event.id,
        reason=reason,
        status=ManualReviewStatus.open,
        proposed_payload=proposed_payload,
    )
    db.add(item)
    db.flush()
    return item


def process_raw_event(db: Session, raw_event_id: uuid.UUID | str) -> None:
    """Обработать raw_event (идемпотентно, без commit — коммитит outbox-обработчик)."""
    event_uuid = (
        raw_event_id if isinstance(raw_event_id, uuid.UUID) else uuid.UUID(str(raw_event_id))
    )
    raw_event = db.get(RawEvent, event_uuid)
    if raw_event is None:
        logger.warning("raw_event %s не найден", event_uuid)
        return
    if raw_event.status in TERMINAL_EVENT_STATUSES:
        logger.info("raw_event %s уже в статусе %s, пропускаю", raw_event.id, raw_event.status)
        return

    try:
        event = WazzupEvent.model_validate(raw_event.payload)
    except ValidationError as exc:
        raw_event.status = EventStatus.failed
        raw_event.error_message = f"invalid_payload: {exc.errors()[0].get('msg')}"
        raw_event.processed_at = datetime.now(UTC)
        record_audit(
            db,
            "raw_event_invalid_payload",
            entity_type="raw_event",
            entity_id=str(raw_event.id),
            details={"error": raw_event.error_message},
        )
        return

    channel = event.channel
    existing_message = db.scalar(
        select(InboundMessage).where(
            InboundMessage.channel == channel,
            InboundMessage.external_chat_id == event.chat_id,
            InboundMessage.external_message_id == event.message_id,
        )
    )
    if existing_message is not None:
        logger.info(
            "Сообщение %s/%s/%s уже обработано, пропускаю",
            channel.value,
            event.chat_id,
            event.message_id,
        )
        return

    author = event.author
    message = InboundMessage(
        raw_event_id=raw_event.id,
        case_id=None,
        channel=channel,
        external_chat_id=event.chat_id,
        external_message_id=event.message_id,
        author_external_id=author.id if author else None,
        author_name=author.name if author else None,
        direction=event.direction,
        message_type=event.type,
        processing_status="pending",
        text=event.text,
        quote=event.quote,
        attachments=event.attachments,
        sent_at=event.timestamp,
    )
    db.add(message)
    db.flush()

    now = datetime.now(UTC)
    filter_reason: str | None = None
    if event.direction.value != "inbound":
        filter_reason = (
            "system_direction" if event.direction.value == "system" else "outbound_direction"
        )
    elif event.type == "system":
        filter_reason = "system_type"
    elif event.chat_type != "group":
        filter_reason = "unsupported_chat_type"

    if filter_reason is not None:
        message.processing_status = "filtered"
        raw_event.status = EventStatus.processed
        raw_event.processed_at = now
        raw_event.error_message = None
        record_audit(
            db,
            "message_filtered",
            entity_type="raw_event",
            entity_id=str(raw_event.id),
            details={
                "reason": filter_reason,
                "inbound_message_id": str(message.id),
                "channel": channel.value,
                "chat_id": event.chat_id,
                "message_id": event.message_id,
            },
        )
        logger.info("raw_event %s отфильтрован: %s", raw_event.id, filter_reason)
        return

    chat = db.scalar(
        select(Chat).where(
            Chat.channel == channel,
            Chat.external_chat_id == event.chat_id,
        )
    )
    proposed_payload = {
        "channel": channel.value,
        "chat_id": event.chat_id,
        "message_id": event.message_id,
        "text": event.text,
        "author": event.author.model_dump() if event.author else None,
        "timestamp": event.timestamp.isoformat(),
    }

    if chat is None:
        message.processing_status = "manual_review"
        raw_event.status = EventStatus.manual_review
        raw_event.error_message = "chat_not_found"
        raw_event.processed_at = now
        _ensure_manual_review(
            db,
            raw_event=raw_event,
            reason=ManualReviewReason.chat_not_found,
            proposed_payload=proposed_payload,
        )
        record_audit(
            db,
            "manual_review_created",
            entity_type="raw_event",
            entity_id=str(raw_event.id),
            details={"reason": ManualReviewReason.chat_not_found.value},
        )
        logger.warning(
            "raw_event %s: чат %s/%s не найден", raw_event.id, channel.value, event.chat_id
        )
        return

    company = db.get(Company, chat.company_id)
    if not chat.is_active or company is None or not company.is_active:
        message.processing_status = "manual_review"
        raw_event.status = EventStatus.manual_review
        raw_event.error_message = "company_inactive"
        raw_event.processed_at = now
        _ensure_manual_review(
            db,
            raw_event=raw_event,
            reason=ManualReviewReason.company_inactive,
            proposed_payload=proposed_payload,
        )
        record_audit(
            db,
            "manual_review_created",
            entity_type="raw_event",
            entity_id=str(raw_event.id),
            details={"reason": ManualReviewReason.company_inactive.value},
        )
        logger.warning(
            "raw_event %s: чат или компания неактивны (%s/%s)",
            raw_event.id,
            channel.value,
            event.chat_id,
        )
        return

    from app.services.grouping import schedule_chat_group_flush

    message.processing_status = "pending"
    flush_outbox = schedule_chat_group_flush(db, chat, company, message)
    raw_event.status = EventStatus.processed
    raw_event.processed_at = now
    raw_event.error_message = None
    record_audit(
        db,
        "inbound_message_queued_for_classification",
        entity_type="inbound_message",
        entity_id=str(message.id),
        details={
            "raw_event_id": str(raw_event.id),
            "chat_id": str(chat.id),
            "company_id": str(company.id),
            "channel": channel.value,
            "external_chat_id": event.chat_id,
            "group_flush_outbox_id": str(flush_outbox.id),
            "next_attempt_at": flush_outbox.next_attempt_at.isoformat(),
        },
    )
    logger.info(
        "raw_event %s: сообщение %s добавлено в группу чата (flush outbox=%s)",
        raw_event.id,
        message.id,
        flush_outbox.id,
    )
