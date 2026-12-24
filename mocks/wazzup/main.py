"""Мок Wazzup API: эмуляция вебхуков и исходящих сообщений (SQLite)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from mocks.wazzup.storage import WazzupStorage


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class MockAuthor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    name: str | None = None


class MockEventInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str | None = None
    channel: Literal["telegram", "max"]
    chat_id: str
    chat_type: str = "group"
    message_id: str | None = None
    author: MockAuthor | None = None
    direction: Literal["inbound", "outbound", "system"] = "inbound"
    type: str = "text"
    text: str | None = None
    quote: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    timestamp: datetime | None = None

    @field_validator("event_id", "chat_id", "message_id")
    @classmethod
    def _non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Поле не должно быть пустым")
        return value

    @field_validator("timestamp")
    @classmethod
    def _aware_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("timestamp должен содержать часовой пояс")
        return value


class MockMessageInput(BaseModel):
    channel: Literal["telegram", "max"]
    chat_id: str
    text: str
    message_type: str = "text"
    idempotency_key: str | None = None

    @field_validator("chat_id", "text")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Поле не должно быть пустым")
        return value

    @field_validator("idempotency_key")
    @classmethod
    def _non_empty_key(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("idempotency_key не должен быть пустым")
        return value


class MockFaultInput(BaseModel):
    fail_next_outbound: int = Field(ge=0)
    status_code: int = Field(default=503, ge=400, le=599)


def create_app(db_path: str | None = None) -> FastAPI:
    storage_path = db_path or os.getenv("MOCK_WAZZUP_DB", "/data/wazzup.sqlite3")
    webhook_secret = os.getenv("WEBHOOK_SECRET", "dev-webhook-secret")
    api_webhook_url = os.getenv("API_WEBHOOK_URL", "http://api:8000/api/v1/webhooks/wazzup")
    timeout_seconds = float(os.getenv("WEBHOOK_TIMEOUT_SECONDS", "10"))
    storage = WazzupStorage(storage_path)

    app = FastAPI(
        title="Mock Wazzup API",
        version="0.2.0",
        description=(
            "Мок Wazzup: приём тестовых событий, доставка вебхука с HMAC, "
            "исходящие сообщения и fault injection."
        ),
    )
    app.state.storage = storage
    app.state.webhook_secret = webhook_secret
    app.state.api_webhook_url = api_webhook_url

    def _deliver(event_id: str, body: str, signature: str) -> dict[str, Any]:
        body_bytes = body.encode("utf-8")
        try:
            response = httpx.post(
                api_webhook_url,
                content=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": signature,
                },
                timeout=timeout_seconds,
            )
            status_code = response.status_code
            try:
                response_value: Any = response.json()
            except ValueError:
                response_value = response.text
            ok = 200 <= status_code < 300
            delivery = {
                "ok": ok,
                "status_code": status_code,
                "response": response_value,
                "error": None if ok else f"HTTP {status_code}",
            }
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            delivery = {
                "ok": False,
                "status_code": None,
                "response": None,
                "error": str(exc) or type(exc).__name__,
            }
        storage.add_delivery(event_id, delivery)
        return delivery

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "mock-wazzup"}

    @app.post("/mock/wazzup/events", status_code=201)
    def create_event(payload: MockEventInput) -> dict[str, Any]:
        event_id = payload.event_id or f"evt_{uuid.uuid4().hex}"
        message_id = payload.message_id or f"msg_{uuid.uuid4().hex}"
        timestamp = payload.timestamp or _now_utc()
        event = {
            "event_id": event_id,
            "channel": payload.channel,
            "chat_id": payload.chat_id,
            "chat_type": payload.chat_type,
            "message_id": message_id,
            "author": payload.author.model_dump() if payload.author is not None else None,
            "direction": payload.direction,
            "type": payload.type,
            "text": payload.text,
            "quote": payload.quote,
            "attachments": payload.attachments,
            "timestamp": _format_timestamp(timestamp),
        }
        body = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        signature = hmac.new(
            webhook_secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        storage.save_event(
            event_id=event_id,
            channel=payload.channel,
            chat_id=payload.chat_id,
            message_id=message_id,
            body=body,
            signature=signature,
        )
        delivery = _deliver(event_id, body, signature)
        return {"event": event, "delivery": delivery}

    @app.post("/mock/wazzup/events/{event_id}/redeliver")
    def redeliver_event(event_id: str) -> JSONResponse:
        row = storage.get_event(event_id)
        if row is None:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "not_found", "message": "Событие не найдено"}},
            )
        delivery = _deliver(event_id, row["body"], row["signature"])
        return JSONResponse(status_code=200, content={"event_id": event_id, "delivery": delivery})

    @app.get("/mock/wazzup/events")
    def list_events(
        channel: str | None = None,
        chat_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        rows = storage.list_events(channel=channel, chat_id=chat_id, limit=limit)
        events = []
        for row in rows:
            event = json.loads(row["body"])
            event["deliveries"] = storage.get_deliveries(row["event_id"])
            events.append(event)
        return {"events": events}

    @app.get("/mock/wazzup/events/{event_id}")
    def get_event(event_id: str) -> JSONResponse:
        row = storage.get_event(event_id)
        if row is None:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "not_found", "message": "Событие не найдено"}},
            )
        event = json.loads(row["body"])
        event["deliveries"] = storage.get_deliveries(event_id)
        return JSONResponse(status_code=200, content=event)

    @app.post("/mock/wazzup/messages", status_code=201)
    def create_message(payload: MockMessageInput) -> JSONResponse:
        if payload.idempotency_key:
            existing = storage.get_message_by_idempotency_key(payload.idempotency_key)
            if existing is not None:
                return JSONResponse(
                    status_code=200,
                    content={"message_id": existing["message_id"], "status": "duplicate"},
                )
        fault_status = storage.consume_fault()
        if fault_status is not None:
            return JSONResponse(
                status_code=fault_status,
                content={
                    "error": {
                        "code": "injected_failure",
                        "message": "Injected fault for outbound message",
                    }
                },
            )
        message_id = f"wz_{uuid.uuid4().hex}"
        saved = storage.save_message(
            message_id=message_id,
            channel=payload.channel,
            chat_id=payload.chat_id,
            text=payload.text,
            message_type=payload.message_type,
            idempotency_key=payload.idempotency_key,
        )
        if saved.get("duplicate"):
            return JSONResponse(
                status_code=200,
                content={"message_id": saved["message_id"], "status": "duplicate"},
            )
        return JSONResponse(
            status_code=201,
            content={"message_id": saved["message_id"], "status": "accepted"},
        )

    @app.get("/mock/wazzup/messages")
    def list_messages(
        channel: str | None = None,
        chat_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        return {"messages": storage.list_messages(channel=channel, chat_id=chat_id, limit=limit)}

    @app.post("/mock/wazzup/faults")
    def set_faults(payload: MockFaultInput) -> dict[str, int]:
        return storage.set_faults(
            fail_next_outbound=payload.fail_next_outbound,
            status_code=payload.status_code,
        )

    @app.get("/mock/wazzup/faults")
    def get_faults() -> dict[str, int]:
        return storage.get_faults()

    @app.post("/mock/wazzup/reset")
    def reset() -> dict[str, str]:
        storage.reset()
        return {"status": "reset"}

    return app


app = create_app()
