"""Корневой API-роутер.

Health-эндпоинты доступны по `/health/*`. Бизнес-эндпоинты — под `/api/v1`.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.routes.health import health_router
from app.api.routes.webhooks import webhook_router

api_router = APIRouter()

api_router.include_router(health_router)

v1_router = APIRouter(prefix="/api/v1", tags=["api-v1"])
v1_router.include_router(webhook_router)
api_router.include_router(v1_router)
