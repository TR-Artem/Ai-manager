"""Детерминированная маршрутизация обращений и проверка флагов автоматизации."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Category,
    Chat,
    Company,
    Department,
    Employee,
    RoutingRule,
    SystemSetting,
)
from app.models.enums import ManualReviewReason, Urgency

logger = logging.getLogger("app.routing")

RULE_SEARCH_ORDER = (
    "company:category:subcategory",
    "company:category",
    "global:category:subcategory",
    "global:category",
)


def _first_active_rule(
    db: Session,
    *,
    company_id: uuid.UUID | None,
    category_id: uuid.UUID,
    subcategory_id: uuid.UUID | None,
) -> RoutingRule | None:
    stmt = select(RoutingRule).where(
        RoutingRule.category_id == category_id,
        RoutingRule.is_active.is_(True),
    )
    if company_id is None:
        stmt = stmt.where(RoutingRule.company_id.is_(None))
    else:
        stmt = stmt.where(RoutingRule.company_id == company_id)
    if subcategory_id is None:
        stmt = stmt.where(RoutingRule.subcategory_id.is_(None))
    else:
        stmt = stmt.where(RoutingRule.subcategory_id == subcategory_id)
    return db.scalar(stmt.order_by(RoutingRule.created_at, RoutingRule.id).limit(1))


def find_routing_rule(
    db: Session,
    company_id: uuid.UUID | None,
    category_id: uuid.UUID,
    subcategory_id: uuid.UUID | None,
) -> RoutingRule | None:
    """Найти активное правило по приоритету специфичности.

    Порядок:
    1. компания + категория + подкатегория;
    2. компания + категория (подкатегория не задана);
    3. глобальное + категория + подкатегория;
    4. глобальное + категория (подкатегория не задана).
    Внутри варианта берётся первое активное по ``created_at``, ``id``.
    """
    candidates = [
        (company_id, category_id, subcategory_id),
        (company_id, category_id, None),
        (None, category_id, subcategory_id),
        (None, category_id, None),
    ]
    for candidate_company, candidate_category, candidate_subcategory in candidates:
        rule = _first_active_rule(
            db,
            company_id=candidate_company,
            category_id=candidate_category,
            subcategory_id=candidate_subcategory,
        )
        if rule is not None:
            return rule
    return None


def is_employee_available(employee: Employee | None) -> bool:
    """Сотрудник активен, доступен и имеет Bitrix user id для назначения."""
    return bool(
        employee is not None
        and employee.is_active
        and employee.is_available
        and employee.bitrix_user_id is not None
    )


def _load_employee(db: Session, value: Employee | uuid.UUID | str | None) -> Employee | None:
    if value is None:
        return None
    if isinstance(value, Employee):
        return value
    employee_uuid = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    return db.get(Employee, employee_uuid)


def resolve_assignee(
    db: Session,
    rule: RoutingRule,
    *,
    override: Employee | uuid.UUID | str | None = None,
) -> Employee | None:
    """Выбрать исполнителя: override → основной → заместитель → резервный."""
    override_employee = None
    if override is not None:
        try:
            override_employee = _load_employee(db, override)
        except (ValueError, TypeError):
            override_employee = None
    if is_employee_available(override_employee):
        return override_employee

    primary = _load_employee(db, rule.primary_employee_id) if rule.primary_employee_id else None
    if is_employee_available(primary):
        return primary
    if primary is not None and primary.substitute_employee_id:
        substitute = _load_employee(db, primary.substitute_employee_id)
        if is_employee_available(substitute):
            return substitute
    backup = _load_employee(db, rule.backup_employee_id) if rule.backup_employee_id else None
    if is_employee_available(backup):
        return backup
    return None


def bitrix_priority_for(urgency: Urgency | str | None) -> int | None:
    if urgency is None:
        return None
    value = urgency.value if isinstance(urgency, Urgency) else str(urgency)
    if value == Urgency.low.value:
        return 0
    if value == Urgency.normal.value:
        return 1
    if value in (Urgency.high.value, Urgency.critical.value):
        return 2
    return None


@dataclass
class RouteResolution:
    ok: bool
    rule: RoutingRule | None = None
    department: Department | None = None
    employee: Employee | None = None
    sla_due_at: datetime | None = None
    priority: int | None = None
    manual_reason: ManualReviewReason | None = None
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def resolve_route(
    db: Session,
    *,
    company_id: uuid.UUID,
    category_id: uuid.UUID | None,
    subcategory_id: uuid.UUID | None,
    assignee_override: Employee | uuid.UUID | str | None = None,
    now: datetime | None = None,
) -> RouteResolution:
    """Полностью детерминированно определить правило, отдел, исполнителя и SLA."""
    current_time = now or datetime.now(UTC)
    if category_id is None:
        return RouteResolution(
            ok=False,
            manual_reason=ManualReviewReason.no_assignee,
            reason="rule_not_found",
            details={
                "reason": "rule_not_found",
                "company_id": str(company_id),
                "category_id": None,
                "subcategory_id": str(subcategory_id) if subcategory_id else None,
            },
        )

    rule = find_routing_rule(db, company_id, category_id, subcategory_id)
    if rule is None:
        return RouteResolution(
            ok=False,
            manual_reason=ManualReviewReason.no_assignee,
            reason="rule_not_found",
            details={
                "reason": "rule_not_found",
                "company_id": str(company_id),
                "category_id": str(category_id),
                "subcategory_id": str(subcategory_id) if subcategory_id else None,
            },
        )

    base_details = {
        "rule_id": str(rule.id),
        "department_id": str(rule.department_id),
    }

    employee = resolve_assignee(db, rule, override=assignee_override)
    if employee is None:
        return RouteResolution(
            ok=False,
            rule=rule,
            manual_reason=ManualReviewReason.no_assignee,
            reason="no_available_assignee",
            details={**base_details, "reason": "no_available_assignee"},
        )

    if rule.sla_minutes is None:
        return RouteResolution(
            ok=False,
            rule=rule,
            employee=employee,
            manual_reason=ManualReviewReason.other,
            reason="missing_sla",
            details={**base_details, "reason": "missing_sla"},
        )

    if rule.priority is None:
        return RouteResolution(
            ok=False,
            rule=rule,
            employee=employee,
            manual_reason=ManualReviewReason.other,
            reason="missing_priority",
            details={**base_details, "reason": "missing_priority"},
        )

    department = db.get(Department, rule.department_id)
    sla_due_at = current_time + timedelta(minutes=rule.sla_minutes)
    return RouteResolution(
        ok=True,
        rule=rule,
        department=department,
        employee=employee,
        sla_due_at=sla_due_at,
        priority=bitrix_priority_for(rule.priority),
        details=base_details,
    )


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"false", "0", "no", "off", "нет"}:
            return False
        if normalized in {"true", "1", "yes", "on", "да"}:
            return True
    return default


def global_automation_enabled(db: Session) -> bool:
    setting = db.get(SystemSetting, "automation_enabled")
    if setting is None:
        return True
    return _as_bool(setting.value, default=True)


def automation_disabled_scope(
    db: Session,
    *,
    company: Company | None = None,
    chat: Chat | None = None,
    category: Category | None = None,
) -> str | None:
    """Вернуть область, в которой автоматизация выключена, или ``None``."""
    if not global_automation_enabled(db):
        return "global"
    if company is not None and not company.automation_enabled:
        return "company"
    if chat is not None and not chat.automation_enabled:
        return "chat"
    if category is not None and not category.automation_enabled:
        return "category"
    return None


def is_automation_enabled(
    db: Session,
    *,
    company: Company | None = None,
    chat: Chat | None = None,
    category: Category | None = None,
) -> bool:
    return automation_disabled_scope(db, company=company, chat=chat, category=category) is None


def find_risk_manager(
    db: Session,
    company_id: uuid.UUID,
    category_id: uuid.UUID | None,
    subcategory_id: uuid.UUID | None,
) -> Employee | None:
    """Руководитель отдела правила или сотрудник с ролью manager (fallback 103)."""
    if category_id is not None:
        rule = find_routing_rule(db, company_id, category_id, subcategory_id)
        if rule is not None:
            department = db.get(Department, rule.department_id)
            if department is not None and department.head_employee_id is not None:
                head = db.get(Employee, department.head_employee_id)
                if head is not None and head.is_active:
                    return head
    managers = db.scalars(
        select(Employee).where(
            Employee.role == "manager",
            Employee.is_active.is_(True),
        )
    ).all()
    if not managers:
        return None
    for manager in managers:
        if manager.bitrix_user_id == 103:
            return manager
    return managers[0]
