"""Мок Wazzup API (каркас).

На этапе 1 реализован только health-эндпоинт. Бизнес-эндпоинты (приём
исходящих сообщений, эмуляция вебхуков) появятся на этапе 2.
"""

from __future__ import annotations

from fastapi import FastAPI

app = FastAPI(
    title="Mock Wazzup API",
    version="0.1.0",
    description=(
        "Мок Wazzup. На этапе 1 доступен только health-эндпоинт. "
        "Бизнес-эндпоинты (исходящие сообщения, вебхуки) будут добавлены на этапе 2."
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "mock-wazzup"}
