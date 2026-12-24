"""Тесты исходящих сообщений: outbound_messages, outbox, Mock Wazzup клиент."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.wazzup_client as wazzup_client_module
from app.models import (
    AuditLog,
    Case,
    Chat,
    Company,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    ManualReviewReason,
    OutboxStatus,
)
from app.services.outbound import (
    OutboundTemplateError,
    get_or_create_outbound,
    render_template,
    send_outbound_message,
)
from app.services.outbox import claim_pending, process_outbox_item
from app.services.wazzup_client import WazzupPermanentError, WazzupTransientError


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _make_case(db: Session) -> Case:
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert company is not None and chat is not None
    now = datetime.now(UTC)
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.transferred_to_crm,
        first_message_at=now,
        summary="Тестовое обращение",
    )
    db.add(case)
    db.commit()
    return case


def _make_outbound(db: Session, case: Case, key: str = "outbound:test:1") -> OutboundMessage:
    outbound = get_or_create_outbound(
        db,
        case=case,
        channel=Channel.telegram,
        external_chat_id="tg-demo-001",
        message_type="text",
        text="Здравствуйте! Тестовое сообщение.",
        idempotency_key=key,
    )
    db.commit()
    return outbound


def _send_outbox(db: Session, outbound: OutboundMessage) -> OutboxMessage:
    outbox = db.scalar(
        select(OutboxMessage).where(
            OutboxMessage.topic == "outbound.send",
            OutboxMessage.idempotency_key == f"outbound-send:{outbound.id}",
        )
    )
    assert outbox is not None
    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    return outbox


def test_get_or_create_outbound_idempotent(seeded_db: Session) -> None:
    case = _make_case(seeded_db)
    first = _make_outbound(seeded_db, case, "same-key")
    assert first.status == "pending"
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "outbound.send"))
    assert outbox is not None
    assert outbox.payload == {"outbound_message_id": str(first.id)}

    second = get_or_create_outbound(
        seeded_db,
        case=case,
        channel=Channel.telegram,
        external_chat_id="tg-demo-001",
        message_type="text",
        text="Другой текст",
        idempotency_key="same-key",
    )
    seeded_db.commit()
    assert second.id == first.id
    assert second.text == "Здравствуйте! Тестовое сообщение."
    assert second.status == "pending"
    assert len(seeded_db.scalars(select(OutboundMessage)).all()) == 1
    assert (
        len(
            seeded_db.scalars(
                select(OutboxMessage).where(OutboxMessage.topic == "outbound.send")
            ).all()
        )
        == 1
    )


def test_send_outbound_message_success_and_repeat_skips_http(
    seeded_db: Session, monkeypatch
) -> None:
    case = _make_case(seeded_db)
    outbound = _make_outbound(seeded_db, case)
    calls: list[dict[str, Any]] = []

    def fake_post(url, json, timeout):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse(201, {"message_id": "wz_123", "status": "accepted"})

    monkeypatch.setattr(wazzup_client_module.httpx, "post", fake_post)
    send_outbound_message(seeded_db, outbound.id)
    seeded_db.commit()
    seeded_db.refresh(outbound)
    assert outbound.status == "sent"
    assert outbound.external_message_id == "wz_123"
    assert outbound.sent_at is not None
    assert outbound.error is None
    assert len(calls) == 1
    assert calls[0]["json"] == {
        "channel": "telegram",
        "chat_id": "tg-demo-001",
        "text": "Здравствуйте! Тестовое сообщение.",
        "message_type": "text",
        "idempotency_key": outbound.idempotency_key,
    }
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbound_sent"))
    assert audit is not None
    assert audit.details["external_message_id"] == "wz_123"

    send_outbound_message(seeded_db, outbound.id)
    seeded_db.commit()
    assert len(calls) == 1


def test_send_outbound_message_transient_then_retry_with_mock_idempotency(
    seeded_db: Session, monkeypatch
) -> None:
    case = _make_case(seeded_db)
    outbound = _make_outbound(seeded_db, case, "retry-key")
    outbox = _send_outbox(seeded_db, outbound)
    server_messages: dict[str, str] = {}
    requests: list[dict[str, Any]] = []

    def fake_post(url, json, timeout):
        requests.append(json)
        key = json["idempotency_key"]
        if key not in server_messages:
            server_messages[key] = "wz_once"
            raise httpx.ReadTimeout("response lost after accept")
        return FakeResponse(200, {"message_id": server_messages[key], "status": "duplicate"})

    monkeypatch.setattr(wazzup_client_module.httpx, "post", fake_post)
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(outbound)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert "WazzupTransientError" in (outbox.last_error or "")
    assert "response lost" in (outbox.last_error or "")
    assert outbound.status == "pending"
    assert outbound.error is not None

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(outbound)
    assert outbox.status == OutboxStatus.sent
    assert outbox.attempts == 2
    assert outbound.status == "sent"
    assert outbound.external_message_id == "wz_once"
    assert outbound.sent_at is not None
    assert outbound.error is None
    assert len(requests) == 2
    assert requests[0]["idempotency_key"] == requests[1]["idempotency_key"] == "retry-key"
    assert len(server_messages) == 1
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 0


def test_send_outbound_message_permanent_4xx_dead_with_single_review(
    seeded_db: Session, monkeypatch
) -> None:
    case = _make_case(seeded_db)
    outbound = _make_outbound(seeded_db, case, "bad-key")
    outbox = _send_outbox(seeded_db, outbound)

    def fake_post(url, json, timeout):
        return FakeResponse(400, {"error": "bad_request"})

    monkeypatch.setattr(wazzup_client_module.httpx, "post", fake_post)
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(outbound)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 1
    assert outbound.status == "failed"
    assert outbound.error is not None
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbound_failed"))
    assert audit is not None
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error
    assert reviews[0].case_id == case.id

    # Второе упавшее исходящее по тому же кейсу не дублирует integration_error.
    second = _make_outbound(seeded_db, case, "bad-key-2")
    second_outbox = _send_outbox(seeded_db, second)
    assert claim_pending(seeded_db, 10) == [second_outbox.id]
    process_outbox_item(seeded_db, second_outbox.id)
    seeded_db.refresh(second)
    assert second.status == "failed"
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 1


def test_send_outbound_message_transient_max_attempts_dead(seeded_db: Session, monkeypatch) -> None:
    case = _make_case(seeded_db)
    outbound = _make_outbound(seeded_db, case, "timeout-key")
    outbox = _send_outbox(seeded_db, outbound)
    outbox.max_attempts = 2
    seeded_db.commit()

    def fake_post(url, json, timeout):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(wazzup_client_module.httpx, "post", fake_post)
    for _ in range(2):
        outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        seeded_db.commit()
        assert claim_pending(seeded_db, 10) == [outbox.id]
        process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(outbound)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 2
    assert outbound.status == "failed"
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error


def test_template_render_and_missing_template(seeded_db: Session) -> None:
    text = render_template(
        seeded_db,
        "clarification_generic",
        {"missing_data": "сумма, контрагент"},
    )
    assert "сумма, контрагент" in text
    with pytest.raises(OutboundTemplateError):
        render_template(seeded_db, "does_not_exist", {})


def test_wazzup_client_error_mapping(monkeypatch) -> None:
    def ok_post(url, json, timeout):
        return FakeResponse(201, {"message_id": "wz_1", "status": "accepted"})

    monkeypatch.setattr(wazzup_client_module.httpx, "post", ok_post)
    result = wazzup_client_module.send_message("telegram", "chat", "text", "text", "key-1")
    assert result["message_id"] == "wz_1"

    def _post(status: int, payload: Any):
        def fake(url, json, timeout):
            return FakeResponse(status, payload)

        return fake

    monkeypatch.setattr(
        wazzup_client_module.httpx, "post", _post(503, {"error": {"code": "injected_failure"}})
    )
    with pytest.raises(WazzupTransientError):
        wazzup_client_module.send_message("telegram", "chat", "text")

    monkeypatch.setattr(
        wazzup_client_module.httpx, "post", _post(429, {"error": {"code": "rate_limit"}})
    )
    with pytest.raises(WazzupTransientError):
        wazzup_client_module.send_message("telegram", "chat", "text")

    monkeypatch.setattr(
        wazzup_client_module.httpx, "post", _post(422, {"error": {"code": "validation"}})
    )
    with pytest.raises(WazzupPermanentError):
        wazzup_client_module.send_message("telegram", "chat", "text")

    def timeout_post(url, json, timeout):
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(wazzup_client_module.httpx, "post", timeout_post)
    with pytest.raises(WazzupTransientError):
        wazzup_client_module.send_message("telegram", "chat", "text")
