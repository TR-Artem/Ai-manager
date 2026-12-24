"""Sync-клиент Mock Bitrix24 REST API (httpx)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger("app.bitrix_client")


class BitrixError(Exception):
    """Базовая ошибка клиента Битрикс24."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class BitrixTransientError(BitrixError):
    """Временная ошибка: сеть, таймаут, 429, 5xx."""


class BitrixPermanentError(BitrixError):
    """Постоянная ошибка: 400/401/403/404 и Bitrix-ошибки (USER_NOT_FOUND и т.п.)."""


class BitrixClient:
    """Клиент REST-методов Битрикс24 через ``POST /rest/{method}?auth=...``."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.base_url = (base_url or settings.MOCK_BITRIX24_URL).rstrip("/")
        self.token = token or settings.BITRIX_WEBHOOK_TOKEN
        self.timeout = timeout if timeout is not None else settings.BITRIX_TIMEOUT_SECONDS

    def _call(self, method: str, fields: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/rest/{method}"
        try:
            response = httpx.post(
                url,
                params={"auth": self.token},
                json=fields or {},
                timeout=self.timeout,
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise BitrixTransientError(f"Битрикс24 временно недоступен ({method}): {exc}") from exc

        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        error_code = payload.get("error") if isinstance(payload, dict) else None
        error_description = payload.get("error_description") if isinstance(payload, dict) else None

        if response.status_code == 429 or response.status_code >= 500:
            raise BitrixTransientError(
                f"Битрикс24 временно недоступен ({method}): HTTP {response.status_code}"
                + (f" {error_code}: {error_description}" if error_code else ""),
                code=str(error_code) if error_code else None,
                status_code=response.status_code,
            )

        if response.status_code >= 400 or error_code:
            message = (
                f"Битрикс24 отклонил {method}: "
                f"{error_code or response.status_code} {error_description or ''}".strip()
            )
            raise BitrixPermanentError(
                message,
                code=str(error_code) if error_code else None,
                status_code=response.status_code,
            )

        if not isinstance(payload, dict) or "result" not in payload:
            raise BitrixPermanentError(
                f"Битрикс24 вернул некорректный ответ на {method}",
                status_code=response.status_code,
            )
        return payload["result"]

    def add_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        result = self._call("tasks.task.add", fields)
        if isinstance(result, dict) and "task" in result:
            return result["task"]
        return result

    def update_task(self, task_id: int | str, fields: dict[str, Any]) -> dict[str, Any]:
        payload = dict(fields)
        payload["id"] = task_id
        result = self._call("tasks.task.update", payload)
        if isinstance(result, dict) and "task" in result:
            return result["task"]
        return result

    def get_task(self, task_id: int | str) -> dict[str, Any]:
        result = self._call("tasks.task.get", {"id": task_id})
        if isinstance(result, dict) and "task" in result:
            return result["task"]
        return result

    def list_tasks(
        self,
        filters: dict[str, Any] | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        result = self._call(
            "tasks.task.list",
            {"filter": filters or {}, "limit": limit, "offset": offset},
        )
        if isinstance(result, dict):
            tasks = result.get("tasks", [])
            return list(tasks) if isinstance(tasks, list) else []
        if isinstance(result, list):
            return result
        return []

    def add_comment(self, task_id: int | str, author_id: int, message: str) -> int | str:
        return self._call(
            "task.commentitem.add",
            {
                "TASKID": task_id,
                "FIELDS": {"POST_MESSAGE": message, "AUTHOR_ID": author_id},
            },
        )

    def get_comments(self, task_id: int | str) -> list[dict[str, Any]]:
        result = self._call("task.commentitem.getlist", {"TASKID": task_id})
        return list(result) if isinstance(result, list) else []

    def get_user(self, user_id: int | str) -> dict[str, Any]:
        return self._call("user.get", {"ID": user_id})


def get_bitrix_client() -> BitrixClient:
    """Фабрика клиента (удобно подменять в тестах)."""
    return BitrixClient()
