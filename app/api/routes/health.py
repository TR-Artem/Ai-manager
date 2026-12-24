"""Health-эндпоинты (liveness/readiness)."""

from __future__ import annotations

from fastapi import APIRouter, Response
from redis import Redis
from sqlalchemy import text

from app.core.config import settings
from app.db.session import engine

health_router = APIRouter(prefix="/health", tags=["health"])


@health_router.get("/live")
def live() -> dict:
    return {"status": "ok", "service": "api"}


@health_router.get("/ready")
def ready(response: Response) -> dict:
    checks: dict[str, str] = {}

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"

    try:
        client = Redis.from_url(settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
        client.ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "error"

    if all(value == "ok" for value in checks.values()):
        return {"status": "ok", "checks": checks}

    response.status_code = 503
    return {"status": "unavailable", "checks": checks}
