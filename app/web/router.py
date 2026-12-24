"""Корневой веб-роутер: авторизация, трекер, админка."""

from __future__ import annotations

from fastapi import APIRouter

from app.web.admin import admin_router
from app.web.analytics import analytics_router
from app.web.auth import auth_router
from app.web.tracker import tracker_router

web_router = APIRouter(include_in_schema=False)

web_router.include_router(auth_router)
web_router.include_router(tracker_router)
web_router.include_router(analytics_router)
web_router.include_router(admin_router)
