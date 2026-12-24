"""Тесты вебхука Wazzup: подпись, валидация, идемпотентность, outbox."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.api.routes.webhooks as webhooks_module
from app.core.config import settings
from app.models import AuditLog, OutboxMessage, RawEvent
from app.models.enums import EventStatus, OutboxStatus

URL = "/api/v1/webhooks/wazzup"


def _event_payload(**overrides) -> dict:
    payload = {
        "event_id": "evt_001",
        "channel": "telegram",
        "chat_id": "tg-demo-001",
        "chat_type": "group",
        "message_id": "msg_001",
        "author": {"id": "user_1", "name": "Иван Иванов"},
        "direction": "inbound",
        "type": "text",
        "text": "Здравствуйте, выставите счёт",
        "quote": None,
        "attachments": [],
        "timestamp": "2026-01-01T12:00:00Z",
    }
    payload.update(overrides)
    return payload


def _sign(body: bytes, secret: str | None = None) -> str:
    key = (secret if secret is not None else settings.WEBHOOK_SECRET).encode("utf-8")
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def _headers(body: bytes, signature: str | None = None) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-Webhook-Signature": signature if signature is not None else _sign(body),
    }


def test_webhook_valid_event_creates_raw_event_outbox_and_audit(
    api_client, db_session: Session
) -> None:
    payload = _event_payload(extra_field="kept-in-raw")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers=_headers(body))
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "accepted"
    assert data["message_id"] == "msg_001"

    raw_event = db_session.scalar(select(RawEvent))
    assert raw_event is not None
    assert str(raw_event.id) == data["raw_event_id"]
    assert raw_event.status == EventStatus.received
    assert raw_event.idempotency_key == "telegram:tg-demo-001:msg_001"
    assert raw_event.external_event_id == "evt_001"
    assert raw_event.external_chat_id == "tg-demo-001"
    assert raw_event.external_message_id == "msg_001"
    assert raw_event.payload["extra_field"] == "kept-in-raw"

    outbox = db_session.scalar(select(OutboxMessage))
    assert outbox is not None
    assert outbox.topic == "raw_event.process"
    assert outbox.aggregate_type == "raw_event"
    assert outbox.aggregate_id == raw_event.id
    assert outbox.idempotency_key == f"raw_event:{raw_event.id}:process"
    assert outbox.payload == {"raw_event_id": str(raw_event.id)}
    assert outbox.status == OutboxStatus.pending
    assert outbox.next_attempt_at <= datetime.now(UTC)

    audit = db_session.scalar(select(AuditLog).where(AuditLog.action == "webhook_accepted"))
    assert audit is not None
    assert audit.entity_id == str(raw_event.id)
    assert api_client.dummy_dispatch.calls == 1


def test_webhook_missing_signature_rejected(api_client, db_session: Session) -> None:
    body = json.dumps(_event_payload(), ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert db_session.scalars(select(RawEvent)).all() == []
    assert db_session.scalars(select(OutboxMessage)).all() == []
    assert db_session.scalars(select(AuditLog)).all() == []
    assert api_client.dummy_dispatch.calls == 0


def test_webhook_invalid_signature_rejected(api_client, db_session: Session) -> None:
    body = json.dumps(_event_payload(), ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers=_headers(body, "deadbeef"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert db_session.scalars(select(RawEvent)).all() == []


def test_webhook_invalid_schema_naive_timestamp(api_client, db_session: Session) -> None:
    payload = _event_payload(timestamp="2026-01-01T12:00:00")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers=_headers(body))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert db_session.scalars(select(RawEvent)).all() == []
    assert db_session.scalars(select(OutboxMessage)).all() == []


def test_webhook_invalid_schema_missing_message_id(api_client, db_session: Session) -> None:
    payload = _event_payload()
    payload.pop("message_id")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers=_headers(body))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert db_session.scalars(select(RawEvent)).all() == []
    assert db_session.scalars(select(OutboxMessage)).all() == []


def test_webhook_invalid_json_returns_error_envelope(api_client, db_session: Session) -> None:
    body = b"{not-json"
    response = api_client.post(URL, content=body, headers=_headers(body))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert db_session.scalars(select(RawEvent)).all() == []


def test_webhook_duplicate_same_message_new_event_id(api_client, db_session: Session) -> None:
    first_payload = _event_payload()
    first_body = json.dumps(first_payload, ensure_ascii=False).encode("utf-8")
    first = api_client.post(URL, content=first_body, headers=_headers(first_body))
    assert first.status_code == 202
    raw_event_id = first.json()["raw_event_id"]

    duplicate_payload = _event_payload(event_id="evt_002", text="Другой текст")
    duplicate_body = json.dumps(duplicate_payload, ensure_ascii=False).encode("utf-8")
    second = api_client.post(URL, content=duplicate_body, headers=_headers(duplicate_body))
    assert second.status_code == 200
    second_data = second.json()
    assert second_data == {
        "status": "duplicate",
        "raw_event_id": raw_event_id,
        "message_id": "msg_001",
    }
    assert len(db_session.scalars(select(RawEvent)).all()) == 1
    assert len(db_session.scalars(select(OutboxMessage)).all()) == 1
    duplicate_audit = db_session.scalar(
        select(AuditLog).where(AuditLog.action == "webhook_duplicate")
    )
    assert duplicate_audit is not None
    assert duplicate_audit.entity_id == raw_event_id
    assert api_client.dummy_dispatch.calls == 1


def test_webhook_dispatch_failure_does_not_break_response(
    api_client, db_session: Session, monkeypatch
) -> None:
    class _BrokenDispatch:
        def delay(self, *args, **kwargs) -> None:
            raise RuntimeError("redis is unavailable")

    monkeypatch.setattr(webhooks_module, "dispatch_outbox", _BrokenDispatch())
    body = json.dumps(_event_payload(), ensure_ascii=False).encode("utf-8")
    response = api_client.post(URL, content=body, headers=_headers(body))
    assert response.status_code == 202
    assert len(db_session.scalars(select(RawEvent)).all()) == 1
