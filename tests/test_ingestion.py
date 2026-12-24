"""Тесты обработки raw_event: фильтрация, чат/компания, идемпотентность."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    Chat,
    Company,
    InboundMessage,
    ManualReviewItem,
    OutboxMessage,
    RawEvent,
)
from app.models.enums import (
    Channel,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageDirection,
    OutboxStatus,
)
from app.services.ingestion import process_raw_event


def _payload(**overrides) -> dict:
    payload = {
        "event_id": "evt_1",
        "channel": "telegram",
        "chat_id": "tg-demo-001",
        "chat_type": "group",
        "message_id": "msg_1",
        "author": {"id": "client-1", "name": "Иван"},
        "direction": "inbound",
        "type": "text",
        "text": "Здравствуйте, выставите счёт",
        "quote": None,
        "attachments": [],
        "timestamp": "2026-01-01T12:00:00Z",
    }
    payload.update(overrides)
    return payload


def _add_raw_event(db: Session, payload: dict, key: str | None = None) -> RawEvent:
    raw_event = RawEvent(
        idempotency_key=key or f"key-{uuid.uuid4()}",
        channel=Channel(payload["channel"]),
        external_event_id=payload["event_id"],
        external_chat_id=payload["chat_id"],
        external_message_id=payload["message_id"],
        payload=payload,
        status=EventStatus.received,
    )
    db.add(raw_event)
    db.flush()
    return raw_event


def test_known_active_telegram_chat_creates_message_and_classify_outbox(
    seeded_db: Session,
) -> None:
    raw_event = _add_raw_event(seeded_db, _payload())
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()

    seeded_db.refresh(raw_event)
    assert raw_event.status == EventStatus.processed
    assert raw_event.error_message is None
    assert raw_event.processed_at is not None

    messages = seeded_db.scalars(select(InboundMessage)).all()
    assert len(messages) == 1
    message = messages[0]
    assert message.raw_event_id == raw_event.id
    assert message.case_id is None
    assert message.channel == Channel.telegram
    assert message.external_chat_id == "tg-demo-001"
    assert message.external_message_id == "msg_1"
    assert message.author_external_id == "client-1"
    assert message.author_name == "Иван"
    assert message.direction == MessageDirection.inbound
    assert message.message_type == "text"
    assert message.text == "Здравствуйте, выставите счёт"
    assert message.sent_at is not None
    assert message.processing_status == "pending"

    chat = seeded_db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert chat is not None
    outbox = seeded_db.scalar(select(OutboxMessage))
    assert outbox is not None
    assert outbox.topic == "chat.group.flush"
    assert outbox.aggregate_type == "chat"
    assert outbox.aggregate_id == chat.id
    assert outbox.idempotency_key == f"chat:{chat.id}:group:{message.id}"
    assert outbox.payload["chat_id"] == str(chat.id)
    assert outbox.payload["company_id"] == str(chat.company_id)
    assert outbox.payload["group_started_at"]
    assert outbox.status == OutboxStatus.pending
    now = datetime.now(UTC)
    assert outbox.next_attempt_at > now
    assert outbox.next_attempt_at <= now + timedelta(seconds=60)
    audit = seeded_db.scalar(
        select(AuditLog).where(AuditLog.action == "inbound_message_queued_for_classification")
    )
    assert audit is not None
    assert audit.entity_id == str(message.id)


def test_known_active_max_chat_created(seeded_db: Session) -> None:
    raw_event = _add_raw_event(
        seeded_db,
        _payload(
            channel="max",
            chat_id="max-demo-001",
            message_id="max-msg-1",
        ),
    )
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()

    seeded_db.refresh(raw_event)
    message = seeded_db.scalar(select(InboundMessage))
    assert raw_event.status == EventStatus.processed
    assert message is not None
    assert message.channel == Channel.max
    assert message.external_chat_id == "max-demo-001"
    assert message.processing_status == "pending"
    outbox = seeded_db.scalar(select(OutboxMessage))
    assert outbox is not None
    assert outbox.topic == "chat.group.flush"


def test_unknown_chat_creates_manual_review_once(seeded_db: Session) -> None:
    raw_event = _add_raw_event(
        seeded_db,
        _payload(chat_id="tg-unknown", message_id="msg-unknown"),
    )
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()

    seeded_db.refresh(raw_event)
    assert raw_event.status == EventStatus.manual_review
    assert raw_event.error_message == "chat_not_found"
    assert raw_event.processed_at is not None
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    review = reviews[0]
    assert review.reason == ManualReviewReason.chat_not_found
    assert review.status == ManualReviewStatus.open
    assert review.raw_event_id == raw_event.id
    assert review.proposed_payload["chat_id"] == "tg-unknown"
    assert review.proposed_payload["message_id"] == "msg-unknown"
    assert review.proposed_payload["author"] == {"id": "client-1", "name": "Иван"}
    message = seeded_db.scalar(select(InboundMessage))
    assert message is not None
    assert message.processing_status == "manual_review"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "manual_review_created"))
        is not None
    )

    # Повторный запуск не плодит записи.
    process_raw_event(seeded_db, raw_event.id)
    raw_event.status = EventStatus.received
    seeded_db.flush()
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    assert len(seeded_db.scalars(select(InboundMessage)).all()) == 1
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 1
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_inactive_chat_or_company_goes_to_manual_review(seeded_db: Session) -> None:
    chat = seeded_db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert chat is not None
    chat.is_active = False
    seeded_db.commit()

    raw_event = _add_raw_event(seeded_db, _payload(message_id="msg-inactive-chat"))
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    seeded_db.refresh(raw_event)
    assert raw_event.status == EventStatus.manual_review
    assert raw_event.error_message == "company_inactive"
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.company_inactive
    message = seeded_db.scalar(select(InboundMessage))
    assert message is not None
    assert message.processing_status == "manual_review"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_inactive_company_goes_to_manual_review(seeded_db: Session) -> None:
    company = seeded_db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    company.is_active = False
    seeded_db.commit()

    raw_event = _add_raw_event(seeded_db, _payload(message_id="msg-inactive-company"))
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    seeded_db.refresh(raw_event)
    assert raw_event.status == EventStatus.manual_review
    assert raw_event.error_message == "company_inactive"
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.company_inactive
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_outbound_message_filtered(seeded_db: Session) -> None:
    raw_event = _add_raw_event(
        seeded_db,
        _payload(direction="outbound", message_id="msg-outbound"),
    )
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    seeded_db.refresh(raw_event)
    assert raw_event.status == EventStatus.processed
    message = seeded_db.scalar(select(InboundMessage))
    assert message is not None
    assert message.direction == MessageDirection.outbound
    assert message.case_id is None
    assert message.processing_status == "filtered"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "message_filtered"))
    assert audit is not None
    assert audit.details["reason"] == "outbound_direction"


def test_system_direction_filtered(seeded_db: Session) -> None:
    raw_event = _add_raw_event(seeded_db, _payload(direction="system", message_id="msg-system-dir"))
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "message_filtered"))
    assert audit is not None
    assert audit.details["reason"] == "system_direction"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_system_type_filtered(seeded_db: Session) -> None:
    raw_event = _add_raw_event(
        seeded_db, _payload(direction="inbound", type="system", message_id="msg-system-type")
    )
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "message_filtered"))
    assert audit is not None
    assert audit.details["reason"] == "system_type"
    message = seeded_db.scalar(select(InboundMessage))
    assert message is not None
    assert message.message_type == "system"
    assert message.processing_status == "filtered"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_private_chat_filtered(seeded_db: Session) -> None:
    raw_event = _add_raw_event(
        seeded_db,
        _payload(chat_type="private", message_id="msg-private"),
    )
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "message_filtered"))
    assert audit is not None
    assert audit.details["reason"] == "unsupported_chat_type"
    message = seeded_db.scalar(select(InboundMessage))
    assert message is not None
    assert message.processing_status == "filtered"
    assert seeded_db.scalars(select(OutboxMessage)).all() == []


def test_repeated_process_raw_event_is_idempotent(seeded_db: Session) -> None:
    raw_event = _add_raw_event(seeded_db, _payload(message_id="msg-repeat"))
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    first_outbox = seeded_db.scalar(select(OutboxMessage))
    assert first_outbox is not None

    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    assert len(seeded_db.scalars(select(InboundMessage)).all()) == 1
    assert len(seeded_db.scalars(select(OutboxMessage)).all()) == 1

    raw_event.status = EventStatus.received
    seeded_db.commit()
    process_raw_event(seeded_db, raw_event.id)
    seeded_db.commit()
    assert len(seeded_db.scalars(select(InboundMessage)).all()) == 1
    assert len(seeded_db.scalars(select(OutboxMessage)).all()) == 1
    assert (
        len(
            seeded_db.scalars(
                select(AuditLog).where(
                    AuditLog.action == "inbound_message_queued_for_classification"
                )
            ).all()
        )
        == 1
    )
