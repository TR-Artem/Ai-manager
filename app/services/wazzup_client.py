"""Sync-клиент исходящих сообщений Mock Wazzup (httpx)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger("app.wazzup_client")


class WazzupError(Exception):
    """Базовая ошибка клиента Wazzup."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WazzupTransientError(WazzupError):
    """Временная ошибка: сеть, таймаут, 429, 5xx/503."""


class WazzupPermanentError(WazzupError):
    """Постоянная ошибка: 4xx."""


def send_message(
    channel: Any,
    chat_id: str,
    text: str,
    message_type: str = "text",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Отправить исходящее сообщение в Mock Wazzup."""
    channel_value = getattr(channel, "value", channel)
    url = f"{settings.MOCK_WAZZUP_URL.rstrip('/')}/mock/wazzup/messages"
    payload: dict[str, Any] = {
        "channel": str(channel_value),
        "chat_id": chat_id,
        "text": text,
        "message_type": message_type,
    }
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    try:
        response = httpx.post(url, json=payload, timeout=settings.WAZZUP_TIMEOUT_SECONDS)
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        raise WazzupTransientError(f"Wazzup временно недоступен: {exc}") from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise WazzupTransientError(
            f"Wazzup временно недоступен: HTTP {response.status_code}",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        raise WazzupPermanentError(
            f"Wazzup отклонил сообщение: HTTP {response.status_code}",
            status_code=response.status_code,
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise WazzupTransientError("Wazzup вернул некорректный JSON") from exc
    if not isinstance(data, dict):
        raise WazzupTransientError("Wazzup вернул некорректный ответ")
    return data
