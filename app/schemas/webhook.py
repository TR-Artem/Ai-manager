"""Pydantic-схемы входящих событий Wazzup."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import Channel, MessageDirection


class WazzupAuthor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    name: str | None = None


class WazzupEvent(BaseModel):
    """Событие сообщения Wazzup.

    Лишние поля верхнего уровня игнорируются при валидации, однако сырой JSON
    сохраняется в ``raw_events.payload``.
    """

    model_config = ConfigDict(extra="ignore")

    event_id: str
    channel: Channel
    chat_id: str
    chat_type: str = "group"
    message_id: str
    author: WazzupAuthor | None = None
    direction: MessageDirection = MessageDirection.inbound
    type: str = "text"
    text: str | None = None
    quote: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    timestamp: datetime

    @field_validator("event_id", "chat_id", "message_id")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Поле не должно быть пустым")
        return value

    @field_validator("timestamp")
    @classmethod
    def _timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp должен содержать часовой пояс")
        return value
