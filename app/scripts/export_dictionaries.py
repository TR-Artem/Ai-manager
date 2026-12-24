"""Экспорт справочников в JSON/CSV (без секретов и паролей).

Запуск: ``python -m app.scripts.export_dictionaries [--out DIR] [--format both|json|csv]``.
"""

from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models import (
    Category,
    Chat,
    Company,
    Department,
    Employee,
    MessageTemplate,
    RoutingRule,
    Subcategory,
    SystemSetting,
)

SECRET_MARKERS = ("secret", "password", "token", "api_key", "credential")


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _company_row(item: Company) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "name": item.name,
        "slug": item.slug,
        "is_active": item.is_active,
        "automation_enabled": item.automation_enabled,
        "settings": item.settings or {},
    }


def _chat_row(item: Chat) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "company_id": str(item.company_id),
        "channel": item.channel.value,
        "external_chat_id": item.external_chat_id,
        "title": item.title,
        "is_active": item.is_active,
        "automation_enabled": item.automation_enabled,
    }


def _department_row(item: Department) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "name": item.name,
        "head_employee_id": str(item.head_employee_id) if item.head_employee_id else None,
    }


def _employee_row(item: Employee) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "bitrix_user_id": item.bitrix_user_id,
        "full_name": item.full_name,
        "email": item.email,
        "role": item.role,
        "department_id": str(item.department_id) if item.department_id else None,
        "is_active": item.is_active,
        "is_available": item.is_available,
        "substitute_employee_id": (
            str(item.substitute_employee_id) if item.substitute_employee_id else None
        ),
        "timezone": item.timezone,
    }


def _category_row(item: Category) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "code": item.code,
        "name": item.name,
        "department_id": str(item.department_id),
        "is_active": item.is_active,
        "automation_enabled": item.automation_enabled,
        "sort_order": item.sort_order,
    }


def _subcategory_row(item: Subcategory) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "category_id": str(item.category_id),
        "code": item.code,
        "name": item.name,
        "is_active": item.is_active,
    }


def _routing_rule_row(item: RoutingRule) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "company_id": str(item.company_id) if item.company_id else None,
        "category_id": str(item.category_id),
        "subcategory_id": str(item.subcategory_id) if item.subcategory_id else None,
        "department_id": str(item.department_id),
        "primary_employee_id": (
            str(item.primary_employee_id) if item.primary_employee_id else None
        ),
        "backup_employee_id": str(item.backup_employee_id) if item.backup_employee_id else None,
        "sla_minutes": item.sla_minutes,
        "priority": item.priority.value if item.priority else None,
        "required_data": list(item.required_data or []),
        "is_active": item.is_active,
    }


def _template_row(item: MessageTemplate) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "code": item.code,
        "name": item.name,
        "channel": item.channel.value if item.channel else None,
        "body": item.body,
        "is_active": item.is_active,
    }


def _setting_row(item: SystemSetting) -> dict[str, Any] | None:
    key_lower = item.key.lower()
    if any(marker in key_lower for marker in SECRET_MARKERS):
        return None
    return {
        "key": item.key,
        "value": item.value,
        "description": item.description,
        "updated_at": _iso(item.updated_at),
    }


def collect_dictionaries(db: Session) -> dict[str, list[dict[str, Any]]]:
    """Собрать справочники в виде словарей (без app_users и секретов)."""
    settings_rows = []
    for item in db.scalars(select(SystemSetting).order_by(SystemSetting.key)).all():
        row = _setting_row(item)
        if row is not None:
            settings_rows.append(row)
    return {
        "companies": [_company_row(item) for item in db.scalars(select(Company)).all()],
        "chats": [
            _chat_row(item)
            for item in db.scalars(select(Chat).order_by(Chat.channel, Chat.external_chat_id)).all()
        ],
        "departments": [
            _department_row(item)
            for item in db.scalars(select(Department).order_by(Department.name)).all()
        ],
        "employees": [
            _employee_row(item)
            for item in db.scalars(
                select(Employee).order_by(Employee.bitrix_user_id.nullslast(), Employee.full_name)
            ).all()
        ],
        "categories": [
            _category_row(item)
            for item in db.scalars(
                select(Category).order_by(Category.sort_order, Category.code)
            ).all()
        ],
        "subcategories": [
            _subcategory_row(item)
            for item in db.scalars(
                select(Subcategory).order_by(Subcategory.category_id, Subcategory.code)
            ).all()
        ],
        "routing_rules": [
            _routing_rule_row(item)
            for item in db.scalars(select(RoutingRule).order_by(RoutingRule.created_at)).all()
        ],
        "message_templates": [
            _template_row(item)
            for item in db.scalars(select(MessageTemplate).order_by(MessageTemplate.code)).all()
        ],
        "system_settings": settings_rows,
    }


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | dict):
        return json.dumps(value, ensure_ascii=False)
    return str(_iso(value))


def export_dictionaries(
    db: Session,
    out_dir: Path | str,
    *,
    formats: tuple[str, ...] = ("json", "csv"),
) -> list[Path]:
    """Записать справочники в ``out_dir``; вернуть список созданных файлов."""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    data = collect_dictionaries(db)
    written: list[Path] = []
    for name, rows in data.items():
        if "json" in formats:
            target = directory / f"{name}.json"
            target.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            written.append(target)
        if "csv" in formats:
            target = directory / f"{name}.csv"
            fieldnames: list[str] = []
            for row in rows:
                for key in row:
                    if key not in fieldnames:
                        fieldnames.append(key)
            with target.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter=";")
                if fieldnames:
                    writer.writeheader()
                    for row in rows:
                        writer.writerow({key: _csv_value(row.get(key)) for key in fieldnames})
            written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Экспорт справочников в JSON/CSV")
    parser.add_argument("--out", type=Path, default=Path("exports"), help="Каталог выгрузки")
    parser.add_argument(
        "--format",
        choices=["both", "json", "csv"],
        default="both",
        help="Формат выгрузки (по умолчанию оба)",
    )
    args = parser.parse_args(argv)
    formats = ("json", "csv") if args.format == "both" else (args.format,)
    with SessionLocal() as db:
        files = export_dictionaries(db, args.out, formats=formats)
    print(f"Экспортировано файлов: {len(files)}")
    for path in files:
        print(str(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
