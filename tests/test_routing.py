"""Тесты детерминированной маршрутизации и флагов автоматизации."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Category,
    Chat,
    Company,
    Department,
    Employee,
    RoutingRule,
    Subcategory,
    SystemSetting,
)
from app.models.enums import ManualReviewReason, Urgency
from app.services.routing import (
    automation_disabled_scope,
    bitrix_priority_for,
    find_routing_rule,
    resolve_assignee,
    resolve_route,
)


def _company(db: Session) -> Company:
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    return company


def _category(db: Session, code: str) -> Category:
    category = db.scalar(select(Category).where(Category.code == code))
    assert category is not None
    return category


def _subcategory(db: Session, category: Category, code: str) -> Subcategory:
    subcategory = db.scalar(
        select(Subcategory).where(Subcategory.category_id == category.id, Subcategory.code == code)
    )
    assert subcategory is not None
    return subcategory


def _department(db: Session, name: str) -> Department:
    department = db.scalar(select(Department).where(Department.name == name))
    assert department is not None
    return department


def _employee(db: Session, bitrix_user_id: int) -> Employee:
    employee = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
    assert employee is not None
    return employee


def _rule(db: Session, **values) -> RoutingRule:
    rule = RoutingRule(**values)
    db.add(rule)
    db.commit()
    return rule


def test_rule_specificity_priority(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "realizaciya")
    subcategory = _subcategory(seeded_db, category, "schet")

    seed_rule = find_routing_rule(seeded_db, company.id, category.id, subcategory.id)
    assert seed_rule is not None
    assert seed_rule.company_id == company.id
    assert seed_rule.subcategory_id == subcategory.id

    # Отдельная категория без seed-правил: проверяем все 4 уровня приоритета.
    edo = _category(seeded_db, "edo")
    edo_sub = _subcategory(seeded_db, edo, "otpravka")
    dep_real = _department(seeded_db, "Реализация")
    dep_buh = _department(seeded_db, "Бухгалтерия")
    dep_edo = _department(seeded_db, "ЭДО")
    dep_tax = _department(seeded_db, "Налоги")
    primary = _employee(seeded_db, 101)
    backup = _employee(seeded_db, 102)

    global_cat = _rule(
        seeded_db,
        company_id=None,
        category_id=edo.id,
        subcategory_id=None,
        department_id=dep_real.id,
        sla_minutes=60,
        priority=Urgency.normal,
        required_data=[],
    )
    global_exact = _rule(
        seeded_db,
        company_id=None,
        category_id=edo.id,
        subcategory_id=edo_sub.id,
        department_id=dep_buh.id,
        sla_minutes=60,
        priority=Urgency.normal,
        required_data=[],
    )
    company_cat = _rule(
        seeded_db,
        company_id=company.id,
        category_id=edo.id,
        subcategory_id=None,
        department_id=dep_edo.id,
        sla_minutes=60,
        priority=Urgency.normal,
        required_data=[],
    )
    company_exact = _rule(
        seeded_db,
        company_id=company.id,
        category_id=edo.id,
        subcategory_id=edo_sub.id,
        department_id=dep_tax.id,
        sla_minutes=60,
        priority=Urgency.normal,
        required_data=[],
    )

    assert find_routing_rule(seeded_db, company.id, edo.id, edo_sub.id).id == company_exact.id

    company_exact.is_active = False
    seeded_db.commit()
    assert find_routing_rule(seeded_db, company.id, edo.id, edo_sub.id).id == company_cat.id

    company_cat.is_active = False
    seeded_db.commit()
    assert find_routing_rule(seeded_db, company.id, edo.id, edo_sub.id).id == global_exact.id

    global_exact.is_active = False
    seeded_db.commit()
    assert find_routing_rule(seeded_db, company.id, edo.id, edo_sub.id).id == global_cat.id

    global_cat.is_active = False
    seeded_db.commit()
    assert find_routing_rule(seeded_db, company.id, edo.id, edo_sub.id) is None
    assert primary and backup and dep_tax


def test_rule_first_active_by_created_at(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "edo")
    subcategory = _subcategory(seeded_db, category, "otpravka")
    department = _department(seeded_db, "ЭДО")
    first = _rule(
        seeded_db,
        company_id=None,
        category_id=category.id,
        subcategory_id=subcategory.id,
        department_id=department.id,
        sla_minutes=30,
        priority=Urgency.normal,
        required_data=[],
    )
    second = _rule(
        seeded_db,
        company_id=None,
        category_id=category.id,
        subcategory_id=subcategory.id,
        department_id=department.id,
        sla_minutes=90,
        priority=Urgency.high,
        required_data=[],
    )
    first.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    second.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    seeded_db.commit()
    found = find_routing_rule(seeded_db, company.id, category.id, subcategory.id)
    assert found is not None
    assert found.id == first.id


def test_assignee_selection_primary_substitute_backup(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "realizaciya")
    subcategory = _subcategory(seeded_db, category, "schet")
    rule = find_routing_rule(seeded_db, company.id, category.id, subcategory.id)
    assert rule is not None
    primary = _employee(seeded_db, 101)
    backup = _employee(seeded_db, 102)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    route = resolve_route(
        seeded_db,
        company_id=company.id,
        category_id=category.id,
        subcategory_id=subcategory.id,
        now=now,
    )
    assert route.ok is True
    assert route.employee is not None and route.employee.id == primary.id
    assert route.department is not None and route.department.name == "Реализация"
    assert route.sla_due_at == now + timedelta(minutes=120)
    assert route.priority == 1
    assert route.rule is not None and route.rule.id == rule.id

    substitute = Employee(
        full_name="Заместитель основного",
        role="specialist",
        bitrix_user_id=105,
        department_id=rule.department_id,
        is_active=True,
        is_available=True,
    )
    seeded_db.add(substitute)
    seeded_db.commit()
    primary.substitute_employee_id = substitute.id
    primary.is_available = False
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok and route.employee is not None
    assert route.employee.id == substitute.id

    substitute.is_available = False
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok and route.employee is not None
    assert route.employee.id == backup.id

    # Primary отсутствует — сразу backup.
    primary.is_available = True
    rule.primary_employee_id = None
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok and route.employee is not None
    assert route.employee.id == backup.id

    # Нет ни primary, ни backup → no_assignee.
    rule.backup_employee_id = None
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok is False
    assert route.manual_reason == ManualReviewReason.no_assignee
    assert route.reason == "no_available_assignee"
    assert route.details["reason"] == "no_available_assignee"

    # Неактивный primary не назначается, даже если is_available=True.
    rule.primary_employee_id = primary.id
    rule.backup_employee_id = backup.id
    primary.is_active = False
    seeded_db.commit()
    assignee = resolve_assignee(seeded_db, rule)
    assert assignee is not None and assignee.id == backup.id


def test_assignee_override(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "realizaciya")
    subcategory = _subcategory(seeded_db, category, "schet")
    manager = _employee(seeded_db, 103)
    primary = _employee(seeded_db, 101)

    route = resolve_route(
        seeded_db,
        company_id=company.id,
        category_id=category.id,
        subcategory_id=subcategory.id,
        assignee_override=manager.id,
    )
    assert route.ok and route.employee is not None
    assert route.employee.id == manager.id

    manager.is_available = False
    seeded_db.commit()
    route = resolve_route(
        seeded_db,
        company_id=company.id,
        category_id=category.id,
        subcategory_id=subcategory.id,
        assignee_override=manager.id,
    )
    assert route.ok and route.employee is not None
    assert route.employee.id == primary.id


def test_no_rule_returns_no_assignee(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "edo")
    subcategory = _subcategory(seeded_db, category, "otpravka")
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok is False
    assert route.rule is None
    assert route.employee is None
    assert route.manual_reason == ManualReviewReason.no_assignee
    assert route.reason == "rule_not_found"
    assert route.details["reason"] == "rule_not_found"
    assert route.details["category_id"] == str(category.id)


def test_missing_sla_and_priority_go_to_manual_review(seeded_db: Session) -> None:
    company = _company(seeded_db)
    category = _category(seeded_db, "realizaciya")
    subcategory = _subcategory(seeded_db, category, "schet")
    rule = find_routing_rule(seeded_db, company.id, category.id, subcategory.id)
    assert rule is not None

    rule.sla_minutes = None
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok is False
    assert route.manual_reason == ManualReviewReason.other
    assert route.reason == "missing_sla"
    assert route.details["reason"] == "missing_sla"
    assert route.sla_due_at is None

    rule.sla_minutes = 120
    rule.priority = None
    seeded_db.commit()
    route = resolve_route(
        seeded_db, company_id=company.id, category_id=category.id, subcategory_id=subcategory.id
    )
    assert route.ok is False
    assert route.manual_reason == ManualReviewReason.other
    assert route.reason == "missing_priority"
    assert route.details["reason"] == "missing_priority"
    assert route.priority is None


def test_automation_flags_cover_all_scopes(seeded_db: Session) -> None:
    company = _company(seeded_db)
    chat = seeded_db.scalar(
        select(Chat).where(Chat.channel == "telegram", Chat.external_chat_id == "tg-demo-001")
    )
    category = _category(seeded_db, "realizaciya")
    assert chat is not None
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category) is None
    )

    category.automation_enabled = False
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category)
        == "category"
    )

    chat.automation_enabled = False
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category)
        == "chat"
    )

    company.automation_enabled = False
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category)
        == "company"
    )

    setting = seeded_db.get(SystemSetting, "automation_enabled")
    assert setting is not None
    setting.value = False
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category)
        == "global"
    )
    setting.value = "false"
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category)
        == "global"
    )
    setting.value = True
    company.automation_enabled = True
    chat.automation_enabled = True
    category.automation_enabled = True
    seeded_db.commit()
    assert (
        automation_disabled_scope(seeded_db, company=company, chat=chat, category=category) is None
    )


def test_bitrix_priority_mapping() -> None:
    assert bitrix_priority_for(Urgency.low) == 0
    assert bitrix_priority_for(Urgency.normal) == 1
    assert bitrix_priority_for(Urgency.high) == 2
    assert bitrix_priority_for(Urgency.critical) == 2
    assert bitrix_priority_for("low") == 0
    assert bitrix_priority_for(None) is None
