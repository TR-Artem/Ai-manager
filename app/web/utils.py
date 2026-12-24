"""Общие хелперы веб-интерфейса: сессия, CSRF, flash, роли и рендер шаблонов."""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.datastructures import FormData
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.core.config import settings
from app.core.security import generate_csrf_token

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


class LoginRequired(Exception):
    """Пользователь не авторизован."""


class PermissionDenied(Exception):
    """Недостаточно прав роли."""


def ensure_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token:
        token = generate_csrf_token()
        request.session["csrf_token"] = token
    return str(token)


def verify_csrf_token(request: Request, provided: str | None) -> bool:
    expected = request.session.get("csrf_token")
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(expected), str(provided))


def add_flash(request: Request, message: str, category: str = "success") -> None:
    flashes = list(request.session.get("flashes") or [])
    flashes.append({"message": message, "category": category})
    request.session["flashes"] = flashes


def render(
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    user = request.session.get("user")
    csrf_token = ensure_csrf_token(request)
    flashes = list(request.session.pop("flashes", []) or [])
    ctx: dict[str, Any] = {
        "user": user,
        "csrf_token": csrf_token,
        "flashes": flashes,
        "settings": settings,
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)


def forbidden_response(
    request: Request,
    message: str = "Доступ запрещён",
    *,
    status_code: int = 403,
) -> HTMLResponse:
    return render(request, "forbidden.html", {"message": message}, status_code=status_code)


def require_user(request: Request) -> dict[str, Any]:
    user = request.session.get("user")
    if not user:
        raise LoginRequired()
    return dict(user)


def require_roles(*roles: str):
    allowed = set(roles)

    def dependency(request: Request) -> dict[str, Any]:
        user = require_user(request)
        if user.get("role") not in allowed:
            raise PermissionDenied()
        return user

    return dependency


async def read_form(request: Request) -> FormData:
    return await request.form()


def form_text(form: FormData, name: str) -> str:
    value = form.get(name)
    if value is None:
        return ""
    return str(value).strip()


def form_bool(form: FormData, name: str) -> bool:
    if name not in form:
        return False
    value = str(form.get(name)).strip().lower()
    return value in {"1", "true", "on", "yes", "да"}


def check_csrf(request: Request, form: FormData) -> bool:
    return verify_csrf_token(request, form_text(form, "_csrf"))
