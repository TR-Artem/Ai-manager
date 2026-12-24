"""Тесты outbox: claim/lease, обработка, backoff, dead, recovery."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.ingestion as ingestion_module
from app.core.config import settings
from app.models import AuditLog, InboundMessage, ManualReviewItem, OutboxMessage, RawEvent
from app.models.enums import (
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    OutboxStatus,
)
from app.services.classifier.llm import LLMPermanentError
from app.services.outbox import claim_pending, process_outbox_item, recover_stuck


def _add_outbox(
    db: Session,
    *,
    topic: str = "raw_event.process",
    payload: dict | None = None,
    status: OutboxStatus = OutboxStatus.pending,
    next_attempt_at: datetime | None = None,
    max_attempts: int = 5,
    idempotency_key: str | None = None,
) -> OutboxMessage:
    item = OutboxMessage(
        topic=topic,
        aggregate_type=topic.split(".")[0],
        aggregate_id=uuid.uuid4(),
        idempotency_key=idempotency_key or f"key-{uuid.uuid4()}",
        payload=payload or {},
        status=status,
        attempts=0,
        max_attempts=max_attempts,
        next_attempt_at=next_attempt_at or datetime.now(UTC) - timedelta(seconds=1),
    )
    db.add(item)
    db.commit()
    return item


def _event_payload(chat_id: str = "tg-demo-001", message_id: str = "msg-1") -> dict:
    return {
        "event_id": f"evt-{message_id}",
        "channel": "telegram",
        "chat_id": chat_id,
        "chat_type": "group",
        "message_id": message_id,
        "author": {"id": "client-1", "name": "Иван"},
        "direction": "inbound",
        "type": "text",
        "text": "Здравствуйте, выставите счёт",
        "quote": None,
        "attachments": [],
        "timestamp": "2026-01-01T12:00:00Z",
    }


def test_claim_pending_marks_processing_with_lease(db_session: Session) -> None:
    due = _add_outbox(db_session)
    future = _add_outbox(db_session, next_attempt_at=datetime.now(UTC) + timedelta(hours=1))

    claimed = claim_pending(db_session, 10)
    assert claimed == [due.id]

    db_session.refresh(due)
    assert due.status == OutboxStatus.processing
    assert due.attempts == 1
    assert due.next_attempt_at > datetime.now(UTC)

    db_session.refresh(future)
    assert future.status == OutboxStatus.pending
    assert future.attempts == 0

    assert claim_pending(db_session, 10) == []


def test_successful_processing_marks_sent_atomically(seeded_db: Session) -> None:
    raw_event = RawEvent(
        idempotency_key="tg-demo-001:msg-ok",
        channel="telegram",
        external_chat_id="tg-demo-001",
        external_message_id="msg-ok",
        payload=_event_payload(message_id="msg-ok"),
        status=EventStatus.received,
    )
    seeded_db.add(raw_event)
    seeded_db.commit()
    outbox = _add_outbox(
        seeded_db,
        topic="raw_event.process",
        payload={"raw_event_id": str(raw_event.id)},
    )

    claimed = claim_pending(seeded_db, 10)
    assert claimed == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.sent
    assert outbox.processed_at is not None
    assert outbox.last_error is None
    assert raw_event.status == EventStatus.processed
    assert raw_event.processed_at is not None
    messages = seeded_db.scalars(select(InboundMessage)).all()
    assert len(messages) == 1
    assert messages[0].external_message_id == "msg-ok"
    assert messages[0].processing_status == "pending"
    flush_outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "chat.group.flush")
    )
    assert flush_outbox is not None
    assert flush_outbox.status == OutboxStatus.pending
    assert flush_outbox.payload["chat_id"]


def test_error_schedules_retry_with_exponential_backoff(db_session: Session) -> None:
    outbox = _add_outbox(
        db_session,
        topic="inbound_message.classify",
        payload={"inbound_message_id": "not-a-uuid"},
        idempotency_key="retry-key",
    )
    assert claim_pending(db_session, 10) == [outbox.id]
    before = datetime.now(UTC)
    process_outbox_item(db_session, outbox.id)
    db_session.refresh(outbox)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert outbox.last_error is not None
    first_delay = (outbox.next_attempt_at - before).total_seconds()
    assert first_delay >= settings.OUTBOX_BASE_BACKOFF_SECONDS - 1
    assert first_delay <= settings.OUTBOX_BASE_BACKOFF_SECONDS + 3
    assert (
        db_session.scalar(select(AuditLog).where(AuditLog.action == "outbox_retry_scheduled"))
        is not None
    )

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    assert claim_pending(db_session, 10) == [outbox.id]
    before_second = datetime.now(UTC)
    process_outbox_item(db_session, outbox.id)
    db_session.refresh(outbox)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 2
    second_delay = (outbox.next_attempt_at - before_second).total_seconds()
    expected_second = min(
        settings.OUTBOX_BASE_BACKOFF_SECONDS * 2,
        settings.OUTBOX_MAX_BACKOFF_SECONDS,
    )
    assert second_delay >= expected_second - 1
    assert second_delay <= expected_second + 3


def test_max_attempts_dead_creates_single_integration_review(
    seeded_db: Session, monkeypatch
) -> None:
    raw_event = RawEvent(
        idempotency_key="tg-demo-001:msg-dead",
        channel="telegram",
        external_chat_id="tg-demo-001",
        external_message_id="msg-dead",
        payload=_event_payload(message_id="msg-dead"),
        status=EventStatus.received,
    )
    seeded_db.add(raw_event)
    seeded_db.commit()
    outbox = _add_outbox(
        seeded_db,
        topic="raw_event.process",
        payload={"raw_event_id": str(raw_event.id)},
        max_attempts=2,
    )

    def _boom(db: Session, raw_event_id) -> None:
        raise RuntimeError("processing failed")

    monkeypatch.setattr(ingestion_module, "process_raw_event", _boom)

    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert seeded_db.scalars(select(ManualReviewItem)).all() == []

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 2
    assert "processing failed" in (outbox.last_error or "")
    assert raw_event.status == EventStatus.failed
    assert "processing failed" in (raw_event.error_message or "")
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    review = reviews[0]
    assert review.reason == ManualReviewReason.integration_error
    assert review.status == ManualReviewStatus.open
    assert review.raw_event_id == raw_event.id
    assert seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbox_dead")) is not None

    # Повторная обработка (даже при принудительном processing) не плодит проверки.
    outbox.status = OutboxStatus.processing
    outbox.attempts = 2
    seeded_db.commit()
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.dead
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 1


def test_permanent_llm_error_goes_dead_immediately(seeded_db: Session, monkeypatch) -> None:
    raw_event = RawEvent(
        idempotency_key="tg-demo-001:msg-perm",
        channel="telegram",
        external_chat_id="tg-demo-001",
        external_message_id="msg-perm",
        payload=_event_payload(message_id="msg-perm"),
        status=EventStatus.received,
    )
    seeded_db.add(raw_event)
    seeded_db.commit()
    outbox = _add_outbox(
        seeded_db,
        topic="raw_event.process",
        payload={"raw_event_id": str(raw_event.id)},
        max_attempts=5,
    )

    def _permanent(db: Session, raw_event_id) -> None:
        raise LLMPermanentError("forbidden")

    monkeypatch.setattr(ingestion_module, "process_raw_event", _permanent)
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 1
    assert raw_event.status == EventStatus.failed
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error


def test_recover_stuck_returns_only_expired_leases(db_session: Session) -> None:
    now = datetime.now(UTC)
    expired = _add_outbox(
        db_session,
        status=OutboxStatus.processing,
        next_attempt_at=now - timedelta(seconds=10),
    )
    active = _add_outbox(
        db_session,
        status=OutboxStatus.processing,
        next_attempt_at=now + timedelta(seconds=100),
    )
    pending = _add_outbox(db_session, next_attempt_at=now - timedelta(seconds=10))

    recovered = recover_stuck(db_session, settings.OUTBOX_LEASE_SECONDS)
    assert recovered == 1
    db_session.refresh(expired)
    db_session.refresh(active)
    db_session.refresh(pending)
    assert expired.status == OutboxStatus.pending
    assert expired.next_attempt_at <= datetime.now(UTC)
    assert active.status == OutboxStatus.processing
    assert pending.status == OutboxStatus.pending
