"""Корневой API-роутер.

Health-эндпоинты доступны по `/health/*`. Префикс `/api/v1` зарезервирован под
бизнес-эндпоинты (приём вебхуков, обращения, справочники) на этапе 2.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.routes.health import health_router

api_router = APIRouter()

api_router.include_router(health_router)

# Заготовка под бизнес-API (пока без эндпоинтов).
v1_router = APIRouter(prefix="/api/v1", tags=["api-v1"])
api_router.include_router(v1_router)
