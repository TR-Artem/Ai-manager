"""Авторизация веб-интерфейса и дашборд."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.security import verify_password
from app.db.session import get_db
from app.models import AppUser, Case, Employee, InboundMessage, ManualReviewItem, OutboxMessage
from app.models.enums import ManualReviewStatus, OutboxStatus
from app.services.audit import record_audit
from app.services.routing import global_automation_enabled
from app.web.utils import (
    add_flash,
    check_csrf,
    forbidden_response,
    form_text,
    read_form,
    render,
    require_roles,
    require_user,
)

auth_router = APIRouter(include_in_schema=False)


@auth_router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/", status_code=302)
    return render(request, "login.html", {"error": None, "username": ""})


@auth_router.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    username = form_text(form, "username")
    password = str(form.get("password") or "")
    if not username or not password:
        return render(
            request,
            "login.html",
            {"error": "Введите логин и пароль", "username": username},
            status_code=401,
        )
    user = db.scalar(select(AppUser).where(AppUser.username == username))
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        return render(
            request,
            "login.html",
            {"error": "Неверный логин или пароль", "username": username},
            status_code=401,
        )
    employee = db.get(Employee, user.employee_id) if user.employee_id else None
    request.session["user"] = {
        "id": str(user.id),
        "username": user.username,
        "role": user.role,
        "employee_id": str(user.employee_id) if user.employee_id else None,
        "name": employee.full_name if employee else user.username,
    }
    record_audit(
        db,
        "login_success",
        actor_type="user",
        actor_id=user.username,
        entity_type="app_user",
        entity_id=str(user.id),
        details={"role": user.role},
    )
    db.commit()
    add_flash(request, "Вы вошли в систему")
    return RedirectResponse("/", status_code=302)


@auth_router.get("/logout")
def logout_get(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=302)


@auth_router.post("/logout")
async def logout_post(request: Request):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    request.session.clear()
    return RedirectResponse("/login", status_code=302)


@auth_router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    user: dict = Depends(require_roles("admin", "tracker", "manager")),
    db: Session = Depends(get_db),
):
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    open_reviews = (
        db.scalar(
            select(func.count())
            .select_from(ManualReviewItem)
            .where(ManualReviewItem.status == ManualReviewStatus.open)
        )
        or 0
    )
    cases_today = (
        db.scalar(select(func.count()).select_from(Case).where(Case.created_at >= day_start)) or 0
    )
    messages_today = (
        db.scalar(
            select(func.count())
            .select_from(InboundMessage)
            .where(InboundMessage.created_at >= day_start)
        )
        or 0
    )
    outbox_pending = (
        db.scalar(
            select(func.count())
            .select_from(OutboxMessage)
            .where(OutboxMessage.status.in_([OutboxStatus.pending, OutboxStatus.processing]))
        )
        or 0
    )
    outbox_dead = (
        db.scalar(
            select(func.count())
            .select_from(OutboxMessage)
            .where(OutboxMessage.status == OutboxStatus.dead)
        )
        or 0
    )
    recent_errors = list(
        db.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.status.in_([OutboxStatus.dead, OutboxStatus.failed]))
            .order_by(OutboxMessage.created_at.desc())
            .limit(5)
        ).all()
    )
    recent_reviews = list(
        db.scalars(
            select(ManualReviewItem)
            .where(ManualReviewItem.status == ManualReviewStatus.open)
            .order_by(ManualReviewItem.created_at.desc())
            .limit(5)
        ).all()
    )
    stats = {
        "open_reviews": open_reviews,
        "cases_today": cases_today,
        "messages_today": messages_today,
        "outbox_pending": outbox_pending,
        "outbox_dead": outbox_dead,
    }
    return render(
        request,
        "dashboard.html",
        {
            "stats": stats,
            "recent_errors": recent_errors,
            "recent_reviews": recent_reviews,
            "automation_disabled": not global_automation_enabled(db),
            "user": user,
        },
    )


__all__ = ["auth_router", "require_user"]
