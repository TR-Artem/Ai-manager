"""Мок Bitrix24 API (каркас).

На этапе 1 реализован только health-эндпоинт. REST-подобные методы
(`tasks.task.add`, `user.get` и т.д.) появятся на этапе 2.
"""

from __future__ import annotations

from fastapi import FastAPI

app = FastAPI(
    title="Mock Bitrix24 API",
    version="0.1.0",
    description=(
        "Мок Битрикс24. На этапе 1 доступен только health-эндпоинт. "
        "REST-подобные методы задач/пользователей будут добавлены на этапе 2."
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "mock-bitrix24"}
