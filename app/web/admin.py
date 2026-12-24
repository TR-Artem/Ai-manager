"""Админка справочников, правил, шаблонов, настроек и пользователей (только admin)."""

from __future__ import annotations

import json
import math
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import get_db
from app.models import (
    AppUser,
    Case,
    Category,
    Chat,
    Company,
    Department,
    Employee,
    ManualReviewItem,
    MessageTemplate,
    RoutingRule,
    Subcategory,
    SystemSetting,
)
from app.models.enums import AutomationMode, Channel, Urgency
from app.services.routing import global_automation_enabled
from app.web.utils import (
    add_flash,
    check_csrf,
    forbidden_response,
    form_bool,
    form_text,
    read_form,
    render,
    require_roles,
)

admin_router = APIRouter(prefix="/admin", include_in_schema=False)
admin_required = require_roles("admin")

USER_ROLES = ["admin", "tracker", "manager"]
EMPLOYEE_ROLES = ["specialist", "manager", "admin", "tracker"]
CHANNEL_VALUES = [item.value for item in Channel]
URGENCY_VALUES = [item.value for item in Urgency]
MODE_VALUES = [item.value for item in AutomationMode]


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _parse_int(value: Any, *, default: int | None = None) -> int | None:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _field(
    name: str,
    label: str,
    *,
    type: str = "text",
    value: Any = "",
    options: list[tuple[str, str]] | None = None,
    allow_empty: bool = False,
    required: bool = False,
    hint: str | None = None,
    rows: int = 3,
    readonly: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "type": type,
        "value": value,
        "options": options or [],
        "allow_empty": allow_empty,
        "required": required,
        "hint": hint,
        "rows": rows,
        "readonly": readonly,
    }


def _fields(defs: list[dict[str, Any]], values: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for definition in defs:
        item = dict(definition)
        name = item["name"]
        if name in values:
            item["value"] = values[name]
        result.append(item)
    return result


def _render_form(
    request: Request,
    *,
    title: str,
    action: str,
    fields: list[dict[str, Any]],
    errors: list[str] | None = None,
    cancel_url: str,
    status_code: int = 200,
    template_name: str = "admin/form.html",
    extra: dict[str, Any] | None = None,
):
    context: dict[str, Any] = {
        "title": title,
        "action": action,
        "fields": fields,
        "errors": errors or [],
        "cancel_url": cancel_url,
    }
    if extra:
        context.update(extra)
    return render(request, template_name, context, status_code=status_code)


def _render_list(
    request: Request,
    *,
    title: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    create_url: str,
    create_label: str = "Добавить",
    hint: str | None = None,
):
    return render(
        request,
        "admin/list.html",
        {
            "title": title,
            "columns": columns,
            "rows": rows,
            "create_url": create_url,
            "create_label": create_label,
            "hint": hint,
        },
    )


def _not_found(request: Request, message: str = "Запись не найдена"):
    return render(request, "not_found.html", {"message": message}, status_code=404)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=302)


def _options(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return list(items)


def _settings_json_text(value: Any) -> str:
    if not isinstance(value, dict):
        return "{}"
    return json.dumps(value, ensure_ascii=False, indent=2)


# ===== Компании =====


def _company_defs() -> list[dict[str, Any]]:
    return [
        _field("name", "Название", required=True),
        _field("slug", "Slug", required=True, hint="Уникальный латинский идентификатор"),
        _field("is_active", "Активна", type="checkbox", value=True),
        _field("automation_enabled", "Автоматизация включена", type="checkbox", value=True),
        _field(
            "settings",
            "Settings (JSON)",
            type="textarea",
            rows=6,
            hint='JSON-объект, например {"bitrix_crm_company_id": "1", '
            '"grouping_window_seconds": 45}',
        ),
    ]


def _company_values(company: Company) -> dict[str, Any]:
    return {
        "name": company.name,
        "slug": company.slug,
        "is_active": company.is_active,
        "automation_enabled": company.automation_enabled,
        "settings": _settings_json_text(company.settings),
    }


def _company_form_values(form) -> dict[str, Any]:
    return {
        "name": form_text(form, "name"),
        "slug": form_text(form, "slug"),
        "is_active": form_bool(form, "is_active"),
        "automation_enabled": form_bool(form, "automation_enabled"),
        "settings": str(form.get("settings") or ""),
    }


def _validate_company(
    db: Session, values: dict[str, Any], current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    name = str(values.get("name") or "").strip()
    slug = str(values.get("slug") or "").strip()
    if not name:
        errors.append("Название обязательно")
    if not slug:
        errors.append("Slug обязателен")
    settings_text = str(values.get("settings") or "").strip() or "{}"
    parsed_settings: dict[str, Any] | None = None
    try:
        loaded = json.loads(settings_text)
        if not isinstance(loaded, dict):
            errors.append("settings должен быть JSON-объектом")
        else:
            parsed_settings = loaded
    except json.JSONDecodeError as exc:
        errors.append(f"Некорректный JSON в settings: {exc.msg}")
    if slug:
        existing = db.scalar(select(Company).where(Company.slug == slug))
        if existing is not None and existing.id != current_id:
            errors.append("Компания с таким slug уже существует")
    if errors or parsed_settings is None:
        return None, errors
    return {
        "name": name,
        "slug": slug,
        "is_active": bool(values.get("is_active")),
        "automation_enabled": bool(values.get("automation_enabled")),
        "settings": parsed_settings,
    }, []


@admin_router.get("", response_class=HTMLResponse)
def admin_index(request: Request, user: dict = Depends(admin_required)):
    return _redirect("/admin/companies")


@admin_router.get("/companies", response_class=HTMLResponse)
def companies_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    rows = [
        {
            "cells": [
                company.name,
                company.slug,
                "да" if company.is_active else "нет",
                "да" if company.automation_enabled else "нет",
                _settings_json_text(company.settings),
            ],
            "edit_url": f"/admin/companies/{company.id}/edit",
            "delete_url": f"/admin/companies/{company.id}/delete",
            "inactive": not company.is_active,
        }
        for company in companies
    ]
    return _render_list(
        request,
        title="Компании",
        columns=["Название", "Slug", "Активна", "Автоматизация", "Settings"],
        rows=rows,
        create_url="/admin/companies/new",
    )


@admin_router.get("/companies/new", response_class=HTMLResponse)
def company_new(request: Request, user: dict = Depends(admin_required)):
    return _render_form(
        request,
        title="Новая компания",
        action="/admin/companies",
        fields=_fields(
            _company_defs(), {"is_active": True, "automation_enabled": True, "settings": "{}"}
        ),
        cancel_url="/admin/companies",
    )


@admin_router.post("/companies")
async def company_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _company_form_values(form)
    cleaned, errors = _validate_company(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новая компания",
            action="/admin/companies",
            fields=_fields(_company_defs(), values),
            errors=errors,
            cancel_url="/admin/companies",
            status_code=400,
        )
    db.add(Company(**cleaned))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_form(
            request,
            title="Новая компания",
            action="/admin/companies",
            fields=_fields(_company_defs(), values),
            errors=["Компания с таким slug уже существует"],
            cancel_url="/admin/companies",
            status_code=400,
        )
    add_flash(request, "Компания создана")
    return _redirect("/admin/companies")


@admin_router.get("/companies/{company_id}/edit", response_class=HTMLResponse)
def company_edit(
    request: Request,
    company_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    company_uuid = _parse_uuid(company_id)
    company = db.get(Company, company_uuid) if company_uuid else None
    if company is None:
        return _not_found(request, "Компания не найдена")
    return _render_form(
        request,
        title=f"Компания: {company.name}",
        action=f"/admin/companies/{company.id}",
        fields=_fields(_company_defs(), _company_values(company)),
        cancel_url="/admin/companies",
    )


@admin_router.post("/companies/{company_id}")
async def company_update(
    request: Request,
    company_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    company_uuid = _parse_uuid(company_id)
    company = db.get(Company, company_uuid) if company_uuid else None
    if company is None:
        return _not_found(request, "Компания не найдена")
    values = _company_form_values(form)
    cleaned, errors = _validate_company(db, values, current_id=company.id)
    if errors or cleaned is None:
        return _render_form(
            request,
            title=f"Компания: {company.name}",
            action=f"/admin/companies/{company.id}",
            fields=_fields(_company_defs(), values),
            errors=errors,
            cancel_url="/admin/companies",
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(company, key, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_form(
            request,
            title=f"Компания: {company.name}",
            action=f"/admin/companies/{company.id}",
            fields=_fields(_company_defs(), values),
            errors=["Компания с таким slug уже существует"],
            cancel_url="/admin/companies",
            status_code=400,
        )
    add_flash(request, "Компания сохранена")
    return _redirect("/admin/companies")


@admin_router.post("/companies/{company_id}/delete")
async def company_delete(
    request: Request,
    company_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    company_uuid = _parse_uuid(company_id)
    company = db.get(Company, company_uuid) if company_uuid else None
    if company is None:
        return _not_found(request, "Компания не найдена")
    has_refs = bool(
        db.scalar(select(func.count()).select_from(Chat).where(Chat.company_id == company.id))
        or db.scalar(
            select(func.count())
            .select_from(RoutingRule)
            .where(RoutingRule.company_id == company.id)
        )
        or db.scalar(select(func.count()).select_from(Case).where(Case.company_id == company.id))
    )
    if has_refs:
        company.is_active = False
        add_flash(request, "Компания используется: деактивирована вместо удаления", "warning")
    else:
        db.delete(company)
        add_flash(request, "Компания удалена")
    db.commit()
    return _redirect("/admin/companies")


# ===== Чаты =====


def _chat_defs(db: Session) -> list[dict[str, Any]]:
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    return [
        _field(
            "company_id",
            "Компания",
            type="select",
            options=[(str(company.id), company.name) for company in companies],
            required=True,
        ),
        _field(
            "channel",
            "Канал",
            type="select",
            options=[(value, value) for value in CHANNEL_VALUES],
            required=True,
        ),
        _field("external_chat_id", "ID чата во внешней системе", required=True),
        _field("title", "Название чата"),
        _field("is_active", "Активен", type="checkbox", value=True),
        _field("automation_enabled", "Автоматизация включена", type="checkbox", value=True),
    ]


def _chat_values(chat: Chat) -> dict[str, Any]:
    return {
        "company_id": str(chat.company_id),
        "channel": chat.channel.value,
        "external_chat_id": chat.external_chat_id,
        "title": chat.title or "",
        "is_active": chat.is_active,
        "automation_enabled": chat.automation_enabled,
    }


def _chat_form_values(form) -> dict[str, Any]:
    return {
        "company_id": form_text(form, "company_id"),
        "channel": form_text(form, "channel"),
        "external_chat_id": form_text(form, "external_chat_id"),
        "title": form_text(form, "title"),
        "is_active": form_bool(form, "is_active"),
        "automation_enabled": form_bool(form, "automation_enabled"),
    }


def _validate_chat(
    db: Session, values: dict[str, Any], current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    company_uuid = _parse_uuid(values.get("company_id"))
    company = db.get(Company, company_uuid) if company_uuid else None
    if company is None:
        errors.append("Выберите компанию")
    channel = str(values.get("channel") or "")
    if channel not in CHANNEL_VALUES:
        errors.append("Некорректный канал")
    external_chat_id = str(values.get("external_chat_id") or "").strip()
    if not external_chat_id:
        errors.append("ID чата обязателен")
    if channel in CHANNEL_VALUES and external_chat_id:
        existing = db.scalar(
            select(Chat).where(
                Chat.channel == Channel(channel),
                Chat.external_chat_id == external_chat_id,
            )
        )
        if existing is not None and existing.id != current_id:
            errors.append("Чат с таким каналом и ID уже существует")
    if errors or company is None:
        return None, errors
    return {
        "company_id": company.id,
        "channel": Channel(channel),
        "external_chat_id": external_chat_id,
        "title": str(values.get("title") or "").strip() or None,
        "is_active": bool(values.get("is_active")),
        "automation_enabled": bool(values.get("automation_enabled")),
    }, []


@admin_router.get("/chats", response_class=HTMLResponse)
def chats_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    chats = list(db.scalars(select(Chat).order_by(Chat.channel, Chat.external_chat_id)).all())
    companies = {company.id: company for company in db.scalars(select(Company)).all()}
    rows = [
        {
            "cells": [
                companies[chat.company_id].name if chat.company_id in companies else "—",
                chat.channel.value,
                chat.external_chat_id,
                chat.title or "—",
                "да" if chat.is_active else "нет",
                "да" if chat.automation_enabled else "нет",
            ],
            "edit_url": f"/admin/chats/{chat.id}/edit",
            "delete_url": f"/admin/chats/{chat.id}/delete",
            "inactive": not chat.is_active,
        }
        for chat in chats
    ]
    return _render_list(
        request,
        title="Чаты",
        columns=["Компания", "Канал", "ID чата", "Название", "Активен", "Автоматизация"],
        rows=rows,
        create_url="/admin/chats/new",
    )


@admin_router.get("/chats/new", response_class=HTMLResponse)
def chat_new(request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)):
    return _render_form(
        request,
        title="Новый чат",
        action="/admin/chats",
        fields=_fields(
            _chat_defs(db),
            {"channel": "telegram", "is_active": True, "automation_enabled": True},
        ),
        cancel_url="/admin/chats",
    )


@admin_router.post("/chats")
async def chat_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _chat_form_values(form)
    cleaned, errors = _validate_chat(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новый чат",
            action="/admin/chats",
            fields=_fields(_chat_defs(db), values),
            errors=errors,
            cancel_url="/admin/chats",
            status_code=400,
        )
    db.add(Chat(**cleaned))
    db.commit()
    add_flash(request, "Чат создан")
    return _redirect("/admin/chats")


@admin_router.get("/chats/{chat_id}/edit", response_class=HTMLResponse)
def chat_edit(
    request: Request,
    chat_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    chat_uuid = _parse_uuid(chat_id)
    chat = db.get(Chat, chat_uuid) if chat_uuid else None
    if chat is None:
        return _not_found(request, "Чат не найден")
    return _render_form(
        request,
        title=f"Чат: {chat.channel.value} / {chat.external_chat_id}",
        action=f"/admin/chats/{chat.id}",
        fields=_fields(_chat_defs(db), _chat_values(chat)),
        cancel_url="/admin/chats",
    )


@admin_router.post("/chats/{chat_id}")
async def chat_update(
    request: Request,
    chat_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    chat_uuid = _parse_uuid(chat_id)
    chat = db.get(Chat, chat_uuid) if chat_uuid else None
    if chat is None:
        return _not_found(request, "Чат не найден")
    values = _chat_form_values(form)
    cleaned, errors = _validate_chat(db, values, current_id=chat.id)
    if errors or cleaned is None:
        return _render_form(
            request,
            title=f"Чат: {chat.channel.value} / {chat.external_chat_id}",
            action=f"/admin/chats/{chat.id}",
            fields=_fields(_chat_defs(db), values),
            errors=errors,
            cancel_url="/admin/chats",
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(chat, key, value)
    db.commit()
    add_flash(request, "Чат сохранён")
    return _redirect("/admin/chats")


@admin_router.post("/chats/{chat_id}/delete")
async def chat_delete(
    request: Request,
    chat_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    chat_uuid = _parse_uuid(chat_id)
    chat = db.get(Chat, chat_uuid) if chat_uuid else None
    if chat is None:
        return _not_found(request, "Чат не найден")
    has_cases = bool(
        db.scalar(select(func.count()).select_from(Case).where(Case.chat_id == chat.id))
    )
    if has_cases:
        chat.is_active = False
        add_flash(request, "Чат используется в обращениях: деактивирован", "warning")
    else:
        db.delete(chat)
        add_flash(request, "Чат удалён")
    db.commit()
    return _redirect("/admin/chats")


# ===== Отделы =====


def _department_defs(
    db: Session, *, exclude_employee_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    options = [
        (str(employee.id), f"{employee.full_name} (Bitrix {employee.bitrix_user_id})")
        for employee in employees
        if employee.id != exclude_employee_id
    ]
    return [
        _field("name", "Название", required=True),
        _field(
            "head_employee_id",
            "Руководитель отдела",
            type="select",
            options=options,
            allow_empty=True,
            hint="Используется для эскалации claim_high_risk",
        ),
    ]


@admin_router.get("/departments", response_class=HTMLResponse)
def departments_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    departments = list(db.scalars(select(Department).order_by(Department.name)).all())
    employees = {employee.id: employee for employee in db.scalars(select(Employee)).all()}
    rows = [
        {
            "cells": [
                department.name,
                employees[department.head_employee_id].full_name
                if department.head_employee_id in employees
                else "—",
            ],
            "edit_url": f"/admin/departments/{department.id}/edit",
            "delete_url": f"/admin/departments/{department.id}/delete",
        }
        for department in departments
    ]
    return _render_list(
        request,
        title="Отделы",
        columns=["Название", "Руководитель"],
        rows=rows,
        create_url="/admin/departments/new",
    )


@admin_router.get("/departments/new", response_class=HTMLResponse)
def department_new(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    return _render_form(
        request,
        title="Новый отдел",
        action="/admin/departments",
        fields=_fields(_department_defs(db), {}),
        cancel_url="/admin/departments",
    )


@admin_router.post("/departments")
async def department_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = {
        "name": form_text(form, "name"),
        "head_employee_id": form_text(form, "head_employee_id"),
    }
    errors: list[str] = []
    name = values["name"]
    if not name:
        errors.append("Название обязательно")
    head_uuid = _parse_uuid(values["head_employee_id"])
    if values["head_employee_id"] and head_uuid is None:
        errors.append("Некорректный руководитель")
    elif head_uuid is not None and db.get(Employee, head_uuid) is None:
        errors.append("Руководитель не найден")
    if name and db.scalar(select(Department).where(Department.name == name)):
        errors.append("Отдел с таким названием уже существует")
    if errors:
        return _render_form(
            request,
            title="Новый отдел",
            action="/admin/departments",
            fields=_fields(_department_defs(db), values),
            errors=errors,
            cancel_url="/admin/departments",
            status_code=400,
        )
    db.add(Department(name=name, head_employee_id=head_uuid))
    db.commit()
    add_flash(request, "Отдел создан")
    return _redirect("/admin/departments")


@admin_router.get("/departments/{department_id}/edit", response_class=HTMLResponse)
def department_edit(
    request: Request,
    department_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    department_uuid = _parse_uuid(department_id)
    department = db.get(Department, department_uuid) if department_uuid else None
    if department is None:
        return _not_found(request, "Отдел не найден")
    values = {
        "name": department.name,
        "head_employee_id": str(department.head_employee_id) if department.head_employee_id else "",
    }
    return _render_form(
        request,
        title=f"Отдел: {department.name}",
        action=f"/admin/departments/{department.id}",
        fields=_fields(_department_defs(db), values),
        cancel_url="/admin/departments",
    )


@admin_router.post("/departments/{department_id}")
async def department_update(
    request: Request,
    department_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    department_uuid = _parse_uuid(department_id)
    department = db.get(Department, department_uuid) if department_uuid else None
    if department is None:
        return _not_found(request, "Отдел не найден")
    values = {
        "name": form_text(form, "name"),
        "head_employee_id": form_text(form, "head_employee_id"),
    }
    errors: list[str] = []
    name = values["name"]
    if not name:
        errors.append("Название обязательно")
    head_uuid = _parse_uuid(values["head_employee_id"])
    if values["head_employee_id"] and head_uuid is None:
        errors.append("Некорректный руководитель")
    elif head_uuid is not None and db.get(Employee, head_uuid) is None:
        errors.append("Руководитель не найден")
    if name:
        existing = db.scalar(select(Department).where(Department.name == name))
        if existing is not None and existing.id != department.id:
            errors.append("Отдел с таким названием уже существует")
    if errors:
        return _render_form(
            request,
            title=f"Отдел: {department.name}",
            action=f"/admin/departments/{department.id}",
            fields=_fields(_department_defs(db), values),
            errors=errors,
            cancel_url="/admin/departments",
            status_code=400,
        )
    department.name = name
    department.head_employee_id = head_uuid
    db.commit()
    add_flash(request, "Отдел сохранён")
    return _redirect("/admin/departments")


@admin_router.post("/departments/{department_id}/delete")
async def department_delete(
    request: Request,
    department_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    department_uuid = _parse_uuid(department_id)
    department = db.get(Department, department_uuid) if department_uuid else None
    if department is None:
        return _not_found(request, "Отдел не найден")
    has_refs = bool(
        db.scalar(
            select(func.count())
            .select_from(Employee)
            .where(Employee.department_id == department.id)
        )
        or db.scalar(
            select(func.count())
            .select_from(Category)
            .where(Category.department_id == department.id)
        )
        or db.scalar(
            select(func.count())
            .select_from(RoutingRule)
            .where(RoutingRule.department_id == department.id)
        )
    )
    if has_refs:
        add_flash(
            request,
            "Отдел используется сотрудниками/категориями/правилами и не может быть удалён",
            "error",
        )
    else:
        db.delete(department)
        db.commit()
        add_flash(request, "Отдел удалён")
    return _redirect("/admin/departments")


# ===== Сотрудники =====


def _employee_defs(db: Session, *, current_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    departments = list(db.scalars(select(Department).order_by(Department.name)).all())
    return [
        _field("bitrix_user_id", "Bitrix user id", hint="Целое число, уникальное"),
        _field("full_name", "ФИО", required=True),
        _field("email", "Email"),
        _field(
            "role",
            "Роль",
            type="select",
            options=[(role, role) for role in EMPLOYEE_ROLES],
            required=True,
        ),
        _field(
            "department_id",
            "Отдел",
            type="select",
            options=[(str(department.id), department.name) for department in departments],
            allow_empty=True,
        ),
        _field("is_active", "Активен", type="checkbox", value=True),
        _field(
            "is_available",
            "Доступен для назначения",
            type="checkbox",
            value=True,
            hint="Если снят — заявки идут заместителю или резервному",
        ),
        _field(
            "substitute_employee_id",
            "Заместитель",
            type="select",
            options=[
                (str(employee.id), employee.full_name)
                for employee in employees
                if employee.id != current_id
            ],
            allow_empty=True,
            hint="Назначается, если основной исполнитель недоступен",
        ),
        _field("timezone", "Часовой пояс", value="Europe/Moscow"),
    ]


def _employee_values(employee: Employee | None) -> dict[str, Any]:
    if employee is None:
        return {
            "role": "specialist",
            "is_active": True,
            "is_available": True,
            "timezone": "Europe/Moscow",
        }
    return {
        "bitrix_user_id": "" if employee.bitrix_user_id is None else str(employee.bitrix_user_id),
        "full_name": employee.full_name,
        "email": employee.email or "",
        "role": employee.role,
        "department_id": str(employee.department_id) if employee.department_id else "",
        "is_active": employee.is_active,
        "is_available": employee.is_available,
        "substitute_employee_id": (
            str(employee.substitute_employee_id) if employee.substitute_employee_id else ""
        ),
        "timezone": employee.timezone,
    }


def _employee_form_values(form) -> dict[str, Any]:
    return {
        "bitrix_user_id": form_text(form, "bitrix_user_id"),
        "full_name": form_text(form, "full_name"),
        "email": form_text(form, "email"),
        "role": form_text(form, "role"),
        "department_id": form_text(form, "department_id"),
        "is_active": form_bool(form, "is_active"),
        "is_available": form_bool(form, "is_available"),
        "substitute_employee_id": form_text(form, "substitute_employee_id"),
        "timezone": form_text(form, "timezone") or "Europe/Moscow",
    }


def _validate_employee(
    db: Session, values: dict[str, Any], *, current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    bitrix_raw = str(values.get("bitrix_user_id") or "").strip()
    bitrix_user_id: int | None = None
    if bitrix_raw:
        try:
            bitrix_user_id = int(bitrix_raw)
        except ValueError:
            errors.append("Bitrix user id должен быть целым числом")
    full_name = str(values.get("full_name") or "").strip()
    if not full_name:
        errors.append("ФИО обязательно")
    role = str(values.get("role") or "").strip()
    if role not in EMPLOYEE_ROLES:
        errors.append("Некорректная роль сотрудника")
    department_uuid = _parse_uuid(values.get("department_id"))
    if values.get("department_id") and department_uuid is None:
        errors.append("Некорректный отдел")
    elif department_uuid is not None and db.get(Department, department_uuid) is None:
        errors.append("Отдел не найден")
    substitute_uuid = _parse_uuid(values.get("substitute_employee_id"))
    if values.get("substitute_employee_id") and substitute_uuid is None:
        errors.append("Некорректный заместитель")
    elif substitute_uuid is not None:
        if db.get(Employee, substitute_uuid) is None:
            errors.append("Заместитель не найден")
        if current_id is not None and substitute_uuid == current_id:
            errors.append("Сотрудник не может быть заместителем самому себе")
    timezone = str(values.get("timezone") or "").strip() or "Europe/Moscow"
    if bitrix_user_id is not None:
        existing = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
        if existing is not None and existing.id != current_id:
            errors.append("Сотрудник с таким Bitrix user id уже существует")
    if errors:
        return None, errors
    return {
        "bitrix_user_id": bitrix_user_id,
        "full_name": full_name,
        "email": str(values.get("email") or "").strip() or None,
        "role": role,
        "department_id": department_uuid,
        "is_active": bool(values.get("is_active")),
        "is_available": bool(values.get("is_available")),
        "substitute_employee_id": substitute_uuid,
        "timezone": timezone,
    }, []


@admin_router.get("/employees", response_class=HTMLResponse)
def employees_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    departments = {department.id: department for department in db.scalars(select(Department)).all()}
    rows = [
        {
            "cells": [
                employee.full_name,
                employee.bitrix_user_id if employee.bitrix_user_id is not None else "—",
                employee.email or "—",
                employee.role,
                departments[employee.department_id].name
                if employee.department_id in departments
                else "—",
                "да" if employee.is_active else "нет",
                "да" if employee.is_available else "нет",
            ],
            "edit_url": f"/admin/employees/{employee.id}/edit",
            "delete_url": f"/admin/employees/{employee.id}/delete",
            "inactive": not employee.is_active,
        }
        for employee in employees
    ]
    return _render_list(
        request,
        title="Сотрудники",
        columns=["ФИО", "Bitrix ID", "Email", "Роль", "Отдел", "Активен", "Доступен"],
        rows=rows,
        create_url="/admin/employees/new",
        hint="Недоступный основной исполнитель заменяется заместителем, затем резервным. "
        "Замещение настраивается в карточке сотрудника.",
    )


@admin_router.get("/employees/new", response_class=HTMLResponse)
def employee_new(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    return _render_form(
        request,
        title="Новый сотрудник",
        action="/admin/employees",
        fields=_fields(_employee_defs(db), _employee_values(None)),
        cancel_url="/admin/employees",
    )


@admin_router.post("/employees")
async def employee_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _employee_form_values(form)
    cleaned, errors = _validate_employee(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новый сотрудник",
            action="/admin/employees",
            fields=_fields(_employee_defs(db), values),
            errors=errors,
            cancel_url="/admin/employees",
            status_code=400,
        )
    db.add(Employee(**cleaned))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_form(
            request,
            title="Новый сотрудник",
            action="/admin/employees",
            fields=_fields(_employee_defs(db), values),
            errors=["Сотрудник с таким Bitrix user id уже существует"],
            cancel_url="/admin/employees",
            status_code=400,
        )
    add_flash(request, "Сотрудник создан")
    return _redirect("/admin/employees")


@admin_router.get("/employees/{employee_id}/edit", response_class=HTMLResponse)
def employee_edit(
    request: Request,
    employee_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    employee_uuid = _parse_uuid(employee_id)
    employee = db.get(Employee, employee_uuid) if employee_uuid else None
    if employee is None:
        return _not_found(request, "Сотрудник не найден")
    return _render_form(
        request,
        title=f"Сотрудник: {employee.full_name}",
        action=f"/admin/employees/{employee.id}",
        fields=_fields(_employee_defs(db, current_id=employee.id), _employee_values(employee)),
        cancel_url="/admin/employees",
    )


@admin_router.post("/employees/{employee_id}")
async def employee_update(
    request: Request,
    employee_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    employee_uuid = _parse_uuid(employee_id)
    employee = db.get(Employee, employee_uuid) if employee_uuid else None
    if employee is None:
        return _not_found(request, "Сотрудник не найден")
    values = _employee_form_values(form)
    cleaned, errors = _validate_employee(db, values, current_id=employee.id)
    if errors or cleaned is None:
        return _render_form(
            request,
            title=f"Сотрудник: {employee.full_name}",
            action=f"/admin/employees/{employee.id}",
            fields=_fields(_employee_defs(db, current_id=employee.id), values),
            errors=errors,
            cancel_url="/admin/employees",
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(employee, key, value)
    db.commit()
    add_flash(request, "Сотрудник сохранён")
    return _redirect("/admin/employees")


@admin_router.post("/employees/{employee_id}/delete")
async def employee_delete(
    request: Request,
    employee_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    employee_uuid = _parse_uuid(employee_id)
    employee = db.get(Employee, employee_uuid) if employee_uuid else None
    if employee is None:
        return _not_found(request, "Сотрудник не найден")
    has_refs = bool(
        db.scalar(
            select(func.count())
            .select_from(RoutingRule)
            .where(
                (RoutingRule.primary_employee_id == employee.id)
                | (RoutingRule.backup_employee_id == employee.id)
            )
        )
        or db.scalar(
            select(func.count())
            .select_from(Employee)
            .where(Employee.substitute_employee_id == employee.id)
        )
        or db.scalar(
            select(func.count())
            .select_from(Department)
            .where(Department.head_employee_id == employee.id)
        )
        or db.scalar(
            select(func.count())
            .select_from(ManualReviewItem)
            .where(
                (ManualReviewItem.assigned_to == employee.id)
                | (ManualReviewItem.resolved_by == employee.id)
            )
        )
        or db.scalar(
            select(func.count()).select_from(AppUser).where(AppUser.employee_id == employee.id)
        )
    )
    if has_refs:
        employee.is_active = False
        employee.is_available = False
        add_flash(request, "Сотрудник используется: деактивирован и помечен недоступным", "warning")
    else:
        db.delete(employee)
        add_flash(request, "Сотрудник удалён")
    db.commit()
    return _redirect("/admin/employees")


# ===== Категории и подкатегории =====


def _category_defs(db: Session, *, exclude_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    departments = list(db.scalars(select(Department).order_by(Department.name)).all())
    return [
        _field("code", "Код", required=True, hint="Уникальный латинский код"),
        _field("name", "Название", required=True),
        _field(
            "department_id",
            "Отдел",
            type="select",
            options=[(str(department.id), department.name) for department in departments],
            required=True,
        ),
        _field("is_active", "Активна", type="checkbox", value=True),
        _field("automation_enabled", "Автоматизация включена", type="checkbox", value=True),
        _field("sort_order", "Порядок сортировки", value="0"),
    ]


def _category_values(category: Category | None) -> dict[str, Any]:
    if category is None:
        return {
            "is_active": True,
            "automation_enabled": True,
            "sort_order": "0",
        }
    return {
        "code": category.code,
        "name": category.name,
        "department_id": str(category.department_id),
        "is_active": category.is_active,
        "automation_enabled": category.automation_enabled,
        "sort_order": str(category.sort_order),
    }


def _category_form_values(form) -> dict[str, Any]:
    return {
        "code": form_text(form, "code"),
        "name": form_text(form, "name"),
        "department_id": form_text(form, "department_id"),
        "is_active": form_bool(form, "is_active"),
        "automation_enabled": form_bool(form, "automation_enabled"),
        "sort_order": form_text(form, "sort_order"),
    }


def _validate_category(
    db: Session, values: dict[str, Any], *, current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    code = str(values.get("code") or "").strip()
    name = str(values.get("name") or "").strip()
    if not code:
        errors.append("Код обязателен")
    if not name:
        errors.append("Название обязательно")
    if code:
        existing = db.scalar(select(Category).where(Category.code == code))
        if existing is not None and existing.id != current_id:
            errors.append("Категория с таким кодом уже существует")
    department_uuid = _parse_uuid(values.get("department_id"))
    department = db.get(Department, department_uuid) if department_uuid else None
    if department is None:
        errors.append("Выберите отдел")
    sort_order = _parse_int(values.get("sort_order"), default=0)
    if sort_order is None:
        errors.append("Порядок сортировки должен быть целым числом")
    if errors or department is None or sort_order is None:
        return None, errors
    return {
        "code": code,
        "name": name,
        "department_id": department.id,
        "is_active": bool(values.get("is_active")),
        "automation_enabled": bool(values.get("automation_enabled")),
        "sort_order": sort_order,
    }, []


def _render_category_form(
    request: Request,
    db: Session,
    *,
    category: Category | None,
    fields: list[dict[str, Any]],
    errors: list[str] | None,
    status_code: int = 200,
):
    subcategories: list[Subcategory] = []
    if category is not None:
        subcategories = list(
            db.scalars(
                select(Subcategory)
                .where(Subcategory.category_id == category.id)
                .order_by(Subcategory.code)
            ).all()
        )
    extra = {
        "category": category,
        "subcategories": subcategories,
    }
    return _render_form(
        request,
        title=f"Категория: {category.name}" if category else "Новая категория",
        action=f"/admin/categories/{category.id}" if category else "/admin/categories",
        fields=fields,
        errors=errors,
        cancel_url="/admin/categories",
        status_code=status_code,
        template_name="admin/category_form.html",
        extra=extra,
    )


@admin_router.get("/categories", response_class=HTMLResponse)
def categories_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    categories = list(
        db.scalars(select(Category).order_by(Category.sort_order, Category.code)).all()
    )
    departments = {department.id: department for department in db.scalars(select(Department)).all()}
    sub_counts = dict(
        db.execute(
            select(Subcategory.category_id, func.count()).group_by(Subcategory.category_id)
        ).all()
    )
    rows = [
        {
            "cells": [
                category.code,
                category.name,
                departments[category.department_id].name
                if category.department_id in departments
                else "—",
                "да" if category.is_active else "нет",
                "да" if category.automation_enabled else "нет",
                category.sort_order,
                sub_counts.get(category.id, 0),
            ],
            "edit_url": f"/admin/categories/{category.id}/edit",
            "delete_url": f"/admin/categories/{category.id}/delete",
            "inactive": not category.is_active,
        }
        for category in categories
    ]
    return _render_list(
        request,
        title="Категории",
        columns=["Код", "Название", "Отдел", "Активна", "Автоматизация", "Порядок", "Подкатегорий"],
        rows=rows,
        create_url="/admin/categories/new",
    )


@admin_router.get("/categories/new", response_class=HTMLResponse)
def category_new(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    return _render_form(
        request,
        title="Новая категория",
        action="/admin/categories",
        fields=_fields(_category_defs(db), _category_values(None)),
        cancel_url="/admin/categories",
    )


@admin_router.post("/categories")
async def category_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _category_form_values(form)
    cleaned, errors = _validate_category(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новая категория",
            action="/admin/categories",
            fields=_fields(_category_defs(db), values),
            errors=errors,
            cancel_url="/admin/categories",
            status_code=400,
        )
    category = Category(**cleaned)
    db.add(category)
    db.commit()
    add_flash(request, "Категория создана")
    return _redirect("/admin/categories")


@admin_router.get("/categories/{category_id}/edit", response_class=HTMLResponse)
def category_edit(
    request: Request,
    category_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    category_uuid = _parse_uuid(category_id)
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        return _not_found(request, "Категория не найдена")
    return _render_category_form(
        request,
        db,
        category=category,
        fields=_fields(_category_defs(db, exclude_id=category.id), _category_values(category)),
        errors=[],
    )


@admin_router.post("/categories/{category_id}")
async def category_update(
    request: Request,
    category_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    category_uuid = _parse_uuid(category_id)
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        return _not_found(request, "Категория не найдена")
    values = _category_form_values(form)
    cleaned, errors = _validate_category(db, values, current_id=category.id)
    if errors or cleaned is None:
        return _render_category_form(
            request,
            db,
            category=category,
            fields=_fields(_category_defs(db, exclude_id=category.id), values),
            errors=errors,
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(category, key, value)
    db.commit()
    add_flash(request, "Категория сохранена")
    return _redirect("/admin/categories")


@admin_router.post("/categories/{category_id}/delete")
async def category_delete(
    request: Request,
    category_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    category_uuid = _parse_uuid(category_id)
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        return _not_found(request, "Категория не найдена")
    has_refs = bool(
        db.scalar(
            select(func.count())
            .select_from(Subcategory)
            .where(Subcategory.category_id == category.id)
        )
        or db.scalar(
            select(func.count())
            .select_from(RoutingRule)
            .where(RoutingRule.category_id == category.id)
        )
        or db.scalar(select(func.count()).select_from(Case).where(Case.category_id == category.id))
    )
    if has_refs:
        category.is_active = False
        add_flash(request, "Категория используется: деактивирована вместо удаления", "warning")
    else:
        db.delete(category)
        add_flash(request, "Категория удалена")
    db.commit()
    return _redirect("/admin/categories")


def _subcategory_defs() -> list[dict[str, Any]]:
    return [
        _field("code", "Код", required=True),
        _field("name", "Название", required=True),
        _field("is_active", "Активна", type="checkbox", value=True),
    ]


@admin_router.get("/categories/{category_id}/subcategories/new", response_class=HTMLResponse)
def subcategory_new(
    request: Request,
    category_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    category_uuid = _parse_uuid(category_id)
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        return _not_found(request, "Категория не найдена")
    return _render_form(
        request,
        title=f"Новая подкатегория — {category.name}",
        action=f"/admin/categories/{category.id}/subcategories",
        fields=_fields(_subcategory_defs(), {"is_active": True}),
        cancel_url=f"/admin/categories/{category.id}/edit",
    )


@admin_router.post("/categories/{category_id}/subcategories")
async def subcategory_create(
    request: Request,
    category_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    category_uuid = _parse_uuid(category_id)
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        return _not_found(request, "Категория не найдена")
    values = {
        "code": form_text(form, "code"),
        "name": form_text(form, "name"),
        "is_active": form_bool(form, "is_active"),
    }
    errors: list[str] = []
    code = values["code"]
    name = values["name"]
    if not code:
        errors.append("Код обязателен")
    if not name:
        errors.append("Название обязательно")
    if code and db.scalar(
        select(Subcategory).where(Subcategory.category_id == category.id, Subcategory.code == code)
    ):
        errors.append("Подкатегория с таким кодом уже существует в категории")
    if errors:
        return _render_form(
            request,
            title=f"Новая подкатегория — {category.name}",
            action=f"/admin/categories/{category.id}/subcategories",
            fields=_fields(_subcategory_defs(), values),
            errors=errors,
            cancel_url=f"/admin/categories/{category.id}/edit",
            status_code=400,
        )
    db.add(
        Subcategory(
            category_id=category.id,
            code=code,
            name=name,
            is_active=values["is_active"],
        )
    )
    db.commit()
    add_flash(request, "Подкатегория создана")
    return _redirect(f"/admin/categories/{category.id}/edit")


@admin_router.get("/subcategories/{subcategory_id}/edit", response_class=HTMLResponse)
def subcategory_edit(
    request: Request,
    subcategory_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    sub_uuid = _parse_uuid(subcategory_id)
    subcategory = db.get(Subcategory, sub_uuid) if sub_uuid else None
    if subcategory is None:
        return _not_found(request, "Подкатегория не найдена")
    category = db.get(Category, subcategory.category_id)
    values = {
        "code": subcategory.code,
        "name": subcategory.name,
        "is_active": subcategory.is_active,
    }
    return _render_form(
        request,
        title=f"Подкатегория: {subcategory.name}",
        action=f"/admin/subcategories/{subcategory.id}",
        fields=_fields(_subcategory_defs(), values),
        cancel_url=f"/admin/categories/{category.id}/edit" if category else "/admin/categories",
    )


@admin_router.post("/subcategories/{subcategory_id}")
async def subcategory_update(
    request: Request,
    subcategory_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    sub_uuid = _parse_uuid(subcategory_id)
    subcategory = db.get(Subcategory, sub_uuid) if sub_uuid else None
    if subcategory is None:
        return _not_found(request, "Подкатегория не найдена")
    category = db.get(Category, subcategory.category_id)
    values = {
        "code": form_text(form, "code"),
        "name": form_text(form, "name"),
        "is_active": form_bool(form, "is_active"),
    }
    errors: list[str] = []
    code = values["code"]
    name = values["name"]
    if not code:
        errors.append("Код обязателен")
    if not name:
        errors.append("Название обязательно")
    if code:
        existing = db.scalar(
            select(Subcategory).where(
                Subcategory.category_id == subcategory.category_id,
                Subcategory.code == code,
            )
        )
        if existing is not None and existing.id != subcategory.id:
            errors.append("Подкатегория с таким кодом уже существует в категории")
    if errors:
        return _render_form(
            request,
            title=f"Подкатегория: {subcategory.name}",
            action=f"/admin/subcategories/{subcategory.id}",
            fields=_fields(_subcategory_defs(), values),
            errors=errors,
            cancel_url=f"/admin/categories/{category.id}/edit" if category else "/admin/categories",
            status_code=400,
        )
    subcategory.code = code
    subcategory.name = name
    subcategory.is_active = values["is_active"]
    db.commit()
    add_flash(request, "Подкатегория сохранена")
    return _redirect(f"/admin/categories/{category.id}/edit" if category else "/admin/categories")


@admin_router.post("/subcategories/{subcategory_id}/delete")
async def subcategory_delete(
    request: Request,
    subcategory_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    sub_uuid = _parse_uuid(subcategory_id)
    subcategory = db.get(Subcategory, sub_uuid) if sub_uuid else None
    if subcategory is None:
        return _not_found(request, "Подкатегория не найдена")
    category_id = subcategory.category_id
    has_refs = bool(
        db.scalar(
            select(func.count())
            .select_from(RoutingRule)
            .where(RoutingRule.subcategory_id == subcategory.id)
        )
        or db.scalar(
            select(func.count()).select_from(Case).where(Case.subcategory_id == subcategory.id)
        )
    )
    if has_refs:
        subcategory.is_active = False
        add_flash(request, "Подкатегория используется: деактивирована вместо удаления", "warning")
    else:
        db.delete(subcategory)
        add_flash(request, "Подкатегория удалена")
    db.commit()
    return _redirect(f"/admin/categories/{category_id}/edit")


# ===== Правила маршрутизации =====


def _routing_rule_defs(db: Session) -> list[dict[str, Any]]:
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    categories = list(
        db.scalars(select(Category).order_by(Category.sort_order, Category.code)).all()
    )
    subcategories = list(db.scalars(select(Subcategory).order_by(Subcategory.code)).all())
    departments = list(db.scalars(select(Department).order_by(Department.name)).all())
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    category_names = {category.id: f"{category.name} ({category.code})" for category in categories}
    subcategory_options = [
        (
            str(subcategory.id),
            f"{category_names.get(subcategory.category_id, '—')} / {subcategory.name} "
            f"({subcategory.code})",
        )
        for subcategory in subcategories
    ]
    return [
        _field(
            "company_id",
            "Компания",
            type="select",
            options=[(str(company.id), company.name) for company in companies],
            allow_empty=True,
            hint="Пусто — глобальное правило",
        ),
        _field(
            "category_id",
            "Категория",
            type="select",
            options=[(str(category.id), category_names[category.id]) for category in categories],
            required=True,
        ),
        _field(
            "subcategory_id",
            "Подкатегория",
            type="select",
            options=subcategory_options,
            allow_empty=True,
        ),
        _field(
            "department_id",
            "Отдел",
            type="select",
            options=[(str(department.id), department.name) for department in departments],
            required=True,
        ),
        _field(
            "primary_employee_id",
            "Основной исполнитель",
            type="select",
            options=[
                (str(employee.id), f"{employee.full_name} (Bitrix {employee.bitrix_user_id})")
                for employee in employees
            ],
            allow_empty=True,
        ),
        _field(
            "backup_employee_id",
            "Резервный исполнитель",
            type="select",
            options=[
                (str(employee.id), f"{employee.full_name} (Bitrix {employee.bitrix_user_id})")
                for employee in employees
            ],
            allow_empty=True,
        ),
        _field("sla_minutes", "SLA, минут", required=True, hint="Положительное целое число"),
        _field(
            "priority",
            "Приоритет",
            type="select",
            options=[(value, value) for value in URGENCY_VALUES],
            required=True,
        ),
        _field(
            "required_data",
            "Обязательные данные",
            type="textarea",
            rows=3,
            hint="Коды через запятую или с новой строки: amount, counterparty, basis",
        ),
        _field("is_active", "Активно", type="checkbox", value=True),
    ]


def _routing_rule_values(rule: RoutingRule | None) -> dict[str, Any]:
    if rule is None:
        return {"priority": Urgency.normal.value, "is_active": True, "required_data": ""}
    return {
        "company_id": str(rule.company_id) if rule.company_id else "",
        "category_id": str(rule.category_id),
        "subcategory_id": str(rule.subcategory_id) if rule.subcategory_id else "",
        "department_id": str(rule.department_id),
        "primary_employee_id": str(rule.primary_employee_id) if rule.primary_employee_id else "",
        "backup_employee_id": str(rule.backup_employee_id) if rule.backup_employee_id else "",
        "sla_minutes": "" if rule.sla_minutes is None else str(rule.sla_minutes),
        "priority": rule.priority.value if rule.priority else Urgency.normal.value,
        "required_data": ", ".join(rule.required_data or []),
        "is_active": rule.is_active,
    }


def _parse_required_data(text: str) -> list[str]:
    parts = re.split(r"[,\n;]+", text or "")
    result: list[str] = []
    for part in parts:
        code = part.strip()
        if code and code not in result:
            result.append(code)
    return result


def _routing_rule_form_values(form) -> dict[str, Any]:
    return {
        "company_id": form_text(form, "company_id"),
        "category_id": form_text(form, "category_id"),
        "subcategory_id": form_text(form, "subcategory_id"),
        "department_id": form_text(form, "department_id"),
        "primary_employee_id": form_text(form, "primary_employee_id"),
        "backup_employee_id": form_text(form, "backup_employee_id"),
        "sla_minutes": form_text(form, "sla_minutes"),
        "priority": form_text(form, "priority"),
        "required_data": str(form.get("required_data") or ""),
        "is_active": form_bool(form, "is_active"),
    }


def _validate_routing_rule(
    db: Session, values: dict[str, Any], *, current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    company_uuid = _parse_uuid(values.get("company_id"))
    if values.get("company_id") and company_uuid is None:
        errors.append("Некорректная компания")
    elif company_uuid is not None and db.get(Company, company_uuid) is None:
        errors.append("Компания не найдена")
    category_uuid = _parse_uuid(values.get("category_id"))
    category = db.get(Category, category_uuid) if category_uuid else None
    if category is None:
        errors.append("Выберите категорию")
    subcategory_uuid = _parse_uuid(values.get("subcategory_id"))
    if values.get("subcategory_id") and subcategory_uuid is None:
        errors.append("Некорректная подкатегория")
    elif subcategory_uuid is not None:
        subcategory = db.get(Subcategory, subcategory_uuid)
        if subcategory is None:
            errors.append("Подкатегория не найдена")
        elif category is not None and subcategory.category_id != category.id:
            errors.append("Подкатегория не относится к выбранной категории")
    department_uuid = _parse_uuid(values.get("department_id"))
    if department_uuid is None or db.get(Department, department_uuid) is None:
        errors.append("Выберите отдел")
    primary_uuid = _parse_uuid(values.get("primary_employee_id"))
    if values.get("primary_employee_id") and (
        primary_uuid is None or db.get(Employee, primary_uuid) is None
    ):
        errors.append("Основной исполнитель не найден")
    backup_uuid = _parse_uuid(values.get("backup_employee_id"))
    if values.get("backup_employee_id") and (
        backup_uuid is None or db.get(Employee, backup_uuid) is None
    ):
        errors.append("Резервный исполнитель не найден")
    sla_minutes = _parse_int(str(values.get("sla_minutes") or "").strip())
    if sla_minutes is None or sla_minutes <= 0:
        errors.append("SLA должен быть положительным целым числом минут")
    priority = str(values.get("priority") or "")
    if priority not in URGENCY_VALUES:
        errors.append("Некорректный приоритет")
    if category is not None:
        stmt = select(RoutingRule).where(RoutingRule.category_id == category.id)
        if company_uuid is None:
            stmt = stmt.where(RoutingRule.company_id.is_(None))
        else:
            stmt = stmt.where(RoutingRule.company_id == company_uuid)
        if subcategory_uuid is None:
            stmt = stmt.where(RoutingRule.subcategory_id.is_(None))
        else:
            stmt = stmt.where(RoutingRule.subcategory_id == subcategory_uuid)
        existing = db.scalar(stmt)
        if existing is not None and existing.id != current_id:
            errors.append(
                "Правило для такой комбинации компания/категория/подкатегория уже существует"
            )
    if errors or category is None or department_uuid is None or sla_minutes is None:
        return None, errors
    return {
        "company_id": company_uuid,
        "category_id": category.id,
        "subcategory_id": subcategory_uuid,
        "department_id": department_uuid,
        "primary_employee_id": primary_uuid,
        "backup_employee_id": backup_uuid,
        "sla_minutes": sla_minutes,
        "priority": Urgency(priority),
        "required_data": _parse_required_data(str(values.get("required_data") or "")),
        "is_active": bool(values.get("is_active")),
    }, []


@admin_router.get("/routing-rules", response_class=HTMLResponse)
def routing_rules_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    rules = list(db.scalars(select(RoutingRule).order_by(RoutingRule.created_at)).all())
    companies = {company.id: company for company in db.scalars(select(Company)).all()}
    categories = {category.id: category for category in db.scalars(select(Category)).all()}
    subcategories = {
        subcategory.id: subcategory for subcategory in db.scalars(select(Subcategory)).all()
    }
    departments = {department.id: department for department in db.scalars(select(Department)).all()}
    employees = {employee.id: employee for employee in db.scalars(select(Employee)).all()}
    rows = []
    for rule in rules:
        rows.append(
            {
                "cells": [
                    companies[rule.company_id].name
                    if rule.company_id in companies
                    else "Глобальное",
                    categories[rule.category_id].name if rule.category_id in categories else "—",
                    subcategories[rule.subcategory_id].name
                    if rule.subcategory_id in subcategories
                    else "—",
                    departments[rule.department_id].name
                    if rule.department_id in departments
                    else "—",
                    employees[rule.primary_employee_id].full_name
                    if rule.primary_employee_id in employees
                    else "—",
                    employees[rule.backup_employee_id].full_name
                    if rule.backup_employee_id in employees
                    else "—",
                    rule.sla_minutes if rule.sla_minutes is not None else "—",
                    rule.priority.value if rule.priority else "—",
                    ", ".join(rule.required_data or []) or "—",
                    "да" if rule.is_active else "нет",
                ],
                "edit_url": f"/admin/routing-rules/{rule.id}/edit",
                "delete_url": f"/admin/routing-rules/{rule.id}/delete",
                "inactive": not rule.is_active,
            }
        )
    return _render_list(
        request,
        title="Правила маршрутизации",
        columns=[
            "Компания",
            "Категория",
            "Подкатегория",
            "Отдел",
            "Основной",
            "Резервный",
            "SLA",
            "Приоритет",
            "Данные",
            "Активно",
        ],
        rows=rows,
        create_url="/admin/routing-rules/new",
        hint="Более специфичное правило (компания+категория+подкатегория) имеет приоритет "
        "над правилом компании и глобальным.",
    )


@admin_router.get("/routing-rules/new", response_class=HTMLResponse)
def routing_rule_new(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    return _render_form(
        request,
        title="Новое правило маршрутизации",
        action="/admin/routing-rules",
        fields=_fields(_routing_rule_defs(db), _routing_rule_values(None)),
        cancel_url="/admin/routing-rules",
    )


@admin_router.post("/routing-rules")
async def routing_rule_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _routing_rule_form_values(form)
    cleaned, errors = _validate_routing_rule(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новое правило маршрутизации",
            action="/admin/routing-rules",
            fields=_fields(_routing_rule_defs(db), values),
            errors=errors,
            cancel_url="/admin/routing-rules",
            status_code=400,
        )
    db.add(RoutingRule(**cleaned))
    db.commit()
    add_flash(request, "Правило создано")
    return _redirect("/admin/routing-rules")


@admin_router.get("/routing-rules/{rule_id}/edit", response_class=HTMLResponse)
def routing_rule_edit(
    request: Request,
    rule_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    rule_uuid = _parse_uuid(rule_id)
    rule = db.get(RoutingRule, rule_uuid) if rule_uuid else None
    if rule is None:
        return _not_found(request, "Правило не найдено")
    return _render_form(
        request,
        title="Правило маршрутизации",
        action=f"/admin/routing-rules/{rule.id}",
        fields=_fields(_routing_rule_defs(db), _routing_rule_values(rule)),
        cancel_url="/admin/routing-rules",
    )


@admin_router.post("/routing-rules/{rule_id}")
async def routing_rule_update(
    request: Request,
    rule_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    rule_uuid = _parse_uuid(rule_id)
    rule = db.get(RoutingRule, rule_uuid) if rule_uuid else None
    if rule is None:
        return _not_found(request, "Правило не найдено")
    values = _routing_rule_form_values(form)
    cleaned, errors = _validate_routing_rule(db, values, current_id=rule.id)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Правило маршрутизации",
            action=f"/admin/routing-rules/{rule.id}",
            fields=_fields(_routing_rule_defs(db), values),
            errors=errors,
            cancel_url="/admin/routing-rules",
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(rule, key, value)
    db.commit()
    add_flash(request, "Правило сохранено")
    return _redirect("/admin/routing-rules")


@admin_router.post("/routing-rules/{rule_id}/delete")
async def routing_rule_delete(
    request: Request,
    rule_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    rule_uuid = _parse_uuid(rule_id)
    rule = db.get(RoutingRule, rule_uuid) if rule_uuid else None
    if rule is None:
        return _not_found(request, "Правило не найдено")
    db.delete(rule)
    db.commit()
    add_flash(request, "Правило удалено")
    return _redirect("/admin/routing-rules")


# ===== Шаблоны =====


def _template_defs() -> list[dict[str, Any]]:
    return [
        _field("code", "Код", required=True),
        _field("name", "Название", required=True),
        _field(
            "channel",
            "Канал",
            type="select",
            options=[(value, value) for value in CHANNEL_VALUES],
            allow_empty=True,
            hint="Пусто — для всех каналов",
        ),
        _field(
            "body",
            "Текст шаблона",
            type="textarea",
            rows=5,
            required=True,
            hint="Переменные: {{ missing_data }}, {{ status_label }}",
        ),
        _field("is_active", "Активен", type="checkbox", value=True),
    ]


def _template_values(template: MessageTemplate | None) -> dict[str, Any]:
    if template is None:
        return {"is_active": True}
    return {
        "code": template.code,
        "name": template.name,
        "channel": template.channel.value if template.channel else "",
        "body": template.body,
        "is_active": template.is_active,
    }


def _template_form_values(form) -> dict[str, Any]:
    return {
        "code": form_text(form, "code"),
        "name": form_text(form, "name"),
        "channel": form_text(form, "channel"),
        "body": str(form.get("body") or ""),
        "is_active": form_bool(form, "is_active"),
    }


def _validate_template(
    db: Session, values: dict[str, Any], *, current_id: uuid.UUID | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    code = str(values.get("code") or "").strip()
    name = str(values.get("name") or "").strip()
    body = str(values.get("body") or "")
    channel = str(values.get("channel") or "").strip()
    if not code:
        errors.append("Код обязателен")
    if not name:
        errors.append("Название обязательно")
    if not body.strip():
        errors.append("Текст шаблона обязателен")
    if channel and channel not in CHANNEL_VALUES:
        errors.append("Некорректный канал")
    if code:
        existing = db.scalar(select(MessageTemplate).where(MessageTemplate.code == code))
        if existing is not None and existing.id != current_id:
            errors.append("Шаблон с таким кодом уже существует")
    if errors:
        return None, errors
    return {
        "code": code,
        "name": name,
        "channel": Channel(channel) if channel else None,
        "body": body,
        "is_active": bool(values.get("is_active")),
    }, []


@admin_router.get("/templates", response_class=HTMLResponse)
def templates_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    templates = list(db.scalars(select(MessageTemplate).order_by(MessageTemplate.code)).all())
    rows = [
        {
            "cells": [
                template.code,
                template.name,
                template.channel.value if template.channel else "любой",
                template.body[:80],
                "да" if template.is_active else "нет",
            ],
            "edit_url": f"/admin/templates/{template.id}/edit",
            "delete_url": f"/admin/templates/{template.id}/delete",
            "inactive": not template.is_active,
        }
        for template in templates
    ]
    return _render_list(
        request,
        title="Шаблоны сообщений",
        columns=["Код", "Название", "Канал", "Текст", "Активен"],
        rows=rows,
        create_url="/admin/templates/new",
    )


@admin_router.get("/templates/new", response_class=HTMLResponse)
def template_new(request: Request, user: dict = Depends(admin_required)):
    return _render_form(
        request,
        title="Новый шаблон",
        action="/admin/templates",
        fields=_fields(_template_defs(), _template_values(None)),
        cancel_url="/admin/templates",
    )


@admin_router.post("/templates")
async def template_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _template_form_values(form)
    cleaned, errors = _validate_template(db, values)
    if errors or cleaned is None:
        return _render_form(
            request,
            title="Новый шаблон",
            action="/admin/templates",
            fields=_fields(_template_defs(), values),
            errors=errors,
            cancel_url="/admin/templates",
            status_code=400,
        )
    db.add(MessageTemplate(**cleaned))
    db.commit()
    add_flash(request, "Шаблон создан")
    return _redirect("/admin/templates")


@admin_router.get("/templates/{template_id}/edit", response_class=HTMLResponse)
def template_edit(
    request: Request,
    template_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    template_uuid = _parse_uuid(template_id)
    template = db.get(MessageTemplate, template_uuid) if template_uuid else None
    if template is None:
        return _not_found(request, "Шаблон не найден")
    return _render_form(
        request,
        title=f"Шаблон: {template.code}",
        action=f"/admin/templates/{template.id}",
        fields=_fields(_template_defs(), _template_values(template)),
        cancel_url="/admin/templates",
    )


@admin_router.post("/templates/{template_id}")
async def template_update(
    request: Request,
    template_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    template_uuid = _parse_uuid(template_id)
    template = db.get(MessageTemplate, template_uuid) if template_uuid else None
    if template is None:
        return _not_found(request, "Шаблон не найден")
    values = _template_form_values(form)
    cleaned, errors = _validate_template(db, values, current_id=template.id)
    if errors or cleaned is None:
        return _render_form(
            request,
            title=f"Шаблон: {template.code}",
            action=f"/admin/templates/{template.id}",
            fields=_fields(_template_defs(), values),
            errors=errors,
            cancel_url="/admin/templates",
            status_code=400,
        )
    for key, value in cleaned.items():
        setattr(template, key, value)
    db.commit()
    add_flash(request, "Шаблон сохранён")
    return _redirect("/admin/templates")


@admin_router.post("/templates/{template_id}/delete")
async def template_delete(
    request: Request,
    template_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    template_uuid = _parse_uuid(template_id)
    template = db.get(MessageTemplate, template_uuid) if template_uuid else None
    if template is None:
        return _not_found(request, "Шаблон не найден")
    db.delete(template)
    db.commit()
    add_flash(request, "Шаблон удалён")
    return _redirect("/admin/templates")


# ===== Настройки =====


def _settings_current_values(db: Session) -> dict[str, Any]:
    def get(key: str, default: Any) -> Any:
        item = db.get(SystemSetting, key)
        return item.value if item is not None else default

    return {
        "confidence_auto_threshold": str(
            get("confidence_auto_threshold", settings.CONFIDENCE_AUTO_THRESHOLD)
        ),
        "confidence_manual_threshold": str(
            get("confidence_manual_threshold", settings.CONFIDENCE_MANUAL_THRESHOLD)
        ),
        "default_automation_mode": str(get("default_automation_mode", "test")),
        "grouping_window_seconds": str(
            get("grouping_window_seconds", settings.GROUPING_WINDOW_SECONDS)
        ),
        "automation_enabled": bool(get("automation_enabled", True)),
        "classifier_version": str(get("classifier_version", "v1")),
    }


def _settings_defs() -> list[dict[str, Any]]:
    return [
        _field("confidence_auto_threshold", "Порог auto (0..1)", required=True),
        _field("confidence_manual_threshold", "Порог manual (0..1)", required=True),
        _field(
            "default_automation_mode",
            "Режим по умолчанию",
            type="select",
            options=[(value, value) for value in MODE_VALUES],
            required=True,
        ),
        _field(
            "grouping_window_seconds",
            "Окно группировки, сек",
            required=True,
            hint="0 — без задержки; рекомендуемое 30–60",
        ),
        _field("automation_enabled", "Автоматизация включена глобально", type="checkbox"),
        _field("classifier_version", "Версия классификатора"),
    ]


def _settings_form_values(form) -> dict[str, Any]:
    return {
        "confidence_auto_threshold": form_text(form, "confidence_auto_threshold"),
        "confidence_manual_threshold": form_text(form, "confidence_manual_threshold"),
        "default_automation_mode": form_text(form, "default_automation_mode"),
        "grouping_window_seconds": form_text(form, "grouping_window_seconds"),
        "automation_enabled": form_bool(form, "automation_enabled"),
        "classifier_version": form_text(form, "classifier_version"),
    }


@admin_router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    values = _settings_current_values(db)
    return _render_form(
        request,
        title="Настройки системы",
        action="/admin/settings",
        fields=_fields(_settings_defs(), values),
        cancel_url="/admin/companies",
        extra={"automation_disabled": not global_automation_enabled(db)},
    )


@admin_router.post("/settings")
async def settings_update(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _settings_form_values(form)
    errors: list[str] = []
    auto = _parse_float(values["confidence_auto_threshold"])
    manual = _parse_float(values["confidence_manual_threshold"])
    if auto is None or not (0 <= auto <= 1):
        errors.append("Порог auto должен быть числом от 0 до 1")
    if manual is None or not (0 <= manual <= 1):
        errors.append("Порог manual должен быть числом от 0 до 1")
    if auto is not None and manual is not None and auto < manual:
        errors.append("Порог auto должен быть не меньше порога manual")
    mode = values["default_automation_mode"]
    if mode not in MODE_VALUES:
        errors.append("Некорректный режим автоматизации")
    window = _parse_int(values["grouping_window_seconds"])
    if window is None or window < 0:
        errors.append("Окно группировки должно быть целым числом >= 0")
    classifier_version = values["classifier_version"] or "v1"
    if errors:
        return _render_form(
            request,
            title="Настройки системы",
            action="/admin/settings",
            fields=_fields(_settings_defs(), values),
            errors=errors,
            cancel_url="/admin/companies",
            status_code=400,
            extra={"automation_disabled": not global_automation_enabled(db)},
        )
    updates = {
        "confidence_auto_threshold": (auto, "Порог confidence для автоматической обработки"),
        "confidence_manual_threshold": (manual, "Порог confidence для ручной проверки"),
        "default_automation_mode": (mode, "Режим автоматизации по умолчанию"),
        "grouping_window_seconds": (window, "Окно группировки сообщений, сек"),
        "automation_enabled": (bool(values["automation_enabled"]), "Включена ли автоматизация"),
        "classifier_version": (classifier_version, "Версия классификатора"),
    }
    for key, (value, description) in updates.items():
        item = db.get(SystemSetting, key)
        if item is None:
            db.add(SystemSetting(key=key, value=value, description=description))
        else:
            item.value = value
            item.description = description
    db.commit()
    add_flash(request, "Настройки сохранены")
    return _redirect("/admin/settings")


# ===== Пользователи =====


def _user_defs(db: Session, *, editing: bool) -> list[dict[str, Any]]:
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    return [
        _field("username", "Логин", required=True, readonly=editing),
        _field(
            "password",
            "Пароль" if not editing else "Новый пароль",
            type="password",
            required=not editing,
            hint=None if not editing else "Оставьте пустым, чтобы не менять пароль",
        ),
        _field(
            "role",
            "Роль",
            type="select",
            options=[(role, role) for role in USER_ROLES],
            required=True,
        ),
        _field(
            "employee_id",
            "Сотрудник",
            type="select",
            options=[
                (
                    str(employee.id),
                    f"{employee.full_name} (Bitrix {employee.bitrix_user_id})",
                )
                for employee in employees
            ],
            allow_empty=True,
        ),
        _field("is_active", "Активен", type="checkbox", value=True),
    ]


def _user_values(user: AppUser | None) -> dict[str, Any]:
    if user is None:
        return {"role": "tracker", "is_active": True, "password": ""}
    return {
        "username": user.username,
        "password": "",
        "role": user.role,
        "employee_id": str(user.employee_id) if user.employee_id else "",
        "is_active": user.is_active,
    }


def _user_form_values(form) -> dict[str, Any]:
    return {
        "username": form_text(form, "username"),
        "password": str(form.get("password") or ""),
        "role": form_text(form, "role"),
        "employee_id": form_text(form, "employee_id"),
        "is_active": form_bool(form, "is_active"),
    }


@admin_router.get("/users", response_class=HTMLResponse)
def users_list(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    users = list(db.scalars(select(AppUser).order_by(AppUser.username)).all())
    employees = {employee.id: employee for employee in db.scalars(select(Employee)).all()}
    rows = [
        {
            "cells": [
                app_user.username,
                app_user.role,
                employees[app_user.employee_id].full_name
                if app_user.employee_id in employees
                else "—",
                "да" if app_user.is_active else "нет",
            ],
            "edit_url": f"/admin/users/{app_user.id}/edit",
            "delete_url": None,
            "inactive": not app_user.is_active,
        }
        for app_user in users
    ]
    return _render_list(
        request,
        title="Пользователи веб-интерфейса",
        columns=["Логин", "Роль", "Сотрудник", "Активен"],
        rows=rows,
        create_url="/admin/users/new",
        hint="Пароли хранятся только в виде PBKDF2-хэша и не отображаются.",
    )


@admin_router.get("/users/new", response_class=HTMLResponse)
def user_new(request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)):
    return _render_form(
        request,
        title="Новый пользователь",
        action="/admin/users",
        fields=_fields(_user_defs(db, editing=False), _user_values(None)),
        cancel_url="/admin/users",
    )


@admin_router.post("/users")
async def user_create(
    request: Request, user: dict = Depends(admin_required), db: Session = Depends(get_db)
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    values = _user_form_values(form)
    errors: list[str] = []
    username = values["username"]
    password = values["password"]
    if not username:
        errors.append("Логин обязателен")
    elif db.scalar(select(AppUser).where(AppUser.username == username)):
        errors.append("Пользователь с таким логином уже существует")
    if len(password) < 4:
        errors.append("Пароль должен быть не короче 4 символов")
    if values["role"] not in USER_ROLES:
        errors.append("Некорректная роль")
    employee_uuid = _parse_uuid(values["employee_id"])
    if values["employee_id"] and (employee_uuid is None or db.get(Employee, employee_uuid) is None):
        errors.append("Сотрудник не найден")
    if errors:
        return _render_form(
            request,
            title="Новый пользователь",
            action="/admin/users",
            fields=_fields(_user_defs(db, editing=False), values),
            errors=errors,
            cancel_url="/admin/users",
            status_code=400,
        )
    db.add(
        AppUser(
            username=username,
            password_hash=hash_password(password),
            role=values["role"],
            employee_id=employee_uuid,
            is_active=values["is_active"],
        )
    )
    db.commit()
    add_flash(request, "Пользователь создан")
    return _redirect("/admin/users")


@admin_router.get("/users/{user_id}/edit", response_class=HTMLResponse)
def user_edit(
    request: Request,
    user_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    user_uuid = _parse_uuid(user_id)
    app_user = db.get(AppUser, user_uuid) if user_uuid else None
    if app_user is None:
        return _not_found(request, "Пользователь не найден")
    return _render_form(
        request,
        title=f"Пользователь: {app_user.username}",
        action=f"/admin/users/{app_user.id}",
        fields=_fields(_user_defs(db, editing=True), _user_values(app_user)),
        cancel_url="/admin/users",
    )


@admin_router.post("/users/{user_id}")
async def user_update(
    request: Request,
    user_id: str,
    user: dict = Depends(admin_required),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    user_uuid = _parse_uuid(user_id)
    app_user = db.get(AppUser, user_uuid) if user_uuid else None
    if app_user is None:
        return _not_found(request, "Пользователь не найден")
    values = _user_form_values(form)
    errors: list[str] = []
    if values["role"] not in USER_ROLES:
        errors.append("Некорректная роль")
    employee_uuid = _parse_uuid(values["employee_id"])
    if values["employee_id"] and (employee_uuid is None or db.get(Employee, employee_uuid) is None):
        errors.append("Сотрудник не найден")
    if values["password"] and len(values["password"]) < 4:
        errors.append("Пароль должен быть не короче 4 символов")
    if errors:
        values["username"] = app_user.username
        return _render_form(
            request,
            title=f"Пользователь: {app_user.username}",
            action=f"/admin/users/{app_user.id}",
            fields=_fields(_user_defs(db, editing=True), values),
            errors=errors,
            cancel_url="/admin/users",
            status_code=400,
        )
    app_user.role = values["role"]
    app_user.employee_id = employee_uuid
    app_user.is_active = values["is_active"]
    if values["password"]:
        app_user.password_hash = hash_password(values["password"])
    db.commit()
    add_flash(request, "Пользователь сохранён")
    return _redirect("/admin/users")
