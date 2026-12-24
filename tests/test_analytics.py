"""Тесты аналитики: метрики, фильтры, роли и выгрузка CSV/XLSX."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.analytics as analytics_module
from app.models import (
    AuditLog,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    Department,
    Employee,
    InboundMessage,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
    RawEvent,
    Subcategory,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    MessageDirection,
    OutboxStatus,
    RecommendedAction,
    Urgency,
)
from app.services.analytics import (
    AnalyticsFilters,
    compute_metrics,
    export_csv,
    export_xlsx,
)

DATE_FROM = "2020-01-01"
DATE_TO = "2020-01-31"


class FakeBitrix:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []

    def list_tasks(self, filters=None, *, limit: int = 50, offset: int = 0):
        return self.tasks[offset : offset + limit]


def _dt(day: int, hour: int = 10) -> datetime:
    return datetime(2020, 1, day, hour, 0, tzinfo=UTC)


def _refs(db: Session):
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    return company


def _employee(db: Session, bitrix_user_id: int) -> Employee:
    employee = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
    assert employee is not None
    return employee


def _department(db: Session, name: str) -> Department:
    department = db.scalar(select(Department).where(Department.name == name))
    assert department is not None
    return department


def _category_sub(db: Session, category_code: str, subcategory_code: str):
    category = db.scalar(select(Category).where(Category.code == category_code))
    assert category is not None
    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == subcategory_code
        )
    )
    assert subcategory is not None
    return category, subcategory


def _add_message(
    db: Session,
    case: Case,
    *,
    created_at: datetime,
    direction: MessageDirection = MessageDirection.inbound,
) -> InboundMessage:
    chat = db.get(Chat, case.chat_id)
    assert chat is not None
    raw_event = RawEvent(
        idempotency_key=f"key-{uuid.uuid4()}",
        channel=chat.channel,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"ext-{uuid.uuid4()}",
        payload={},
        status=EventStatus.processed,
    )
    db.add(raw_event)
    db.flush()
    message = InboundMessage(
        raw_event_id=raw_event.id,
        case_id=case.id,
        channel=chat.channel,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"msg-{uuid.uuid4().hex[:12]}",
        author_name="Клиент",
        direction=direction,
        message_type="text",
        processing_status="classified",
        text="Тестовое сообщение",
        sent_at=created_at,
        created_at=created_at,
    )
    db.add(message)
    db.flush()
    db.add(CaseMessage(case_id=case.id, message_id=message.id))
    return message


def _add_case(
    db: Session,
    *,
    company: Company,
    chat: Chat,
    category_code: str,
    subcategory_code: str,
    status: CaseStatus,
    message_class: MessageClass,
    action: RecommendedAction,
    created_at: datetime,
    first_message_at: datetime | None = None,
    transferred_at: datetime | None = None,
    assignee: Employee | None = None,
    department: Department | None = None,
) -> Case:
    category, subcategory = _category_sub(db, category_code, subcategory_code)
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=status,
        message_class=message_class,
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary="Тестовое обращение",
        required_data=[],
        missing_data=[],
        urgency=Urgency.normal,
        confidence=0.95,
        recommended_action=action,
        reason="Тест",
        classifier_version="classifier_v1",
        first_message_at=first_message_at or created_at,
        classified_at=created_at,
        transferred_at=transferred_at,
        assignee_employee_id=assignee.id if assignee else None,
        department_id=department.id if department else None,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(case)
    db.flush()
    return case


def _add_review(
    db: Session,
    case: Case,
    *,
    reason: ManualReviewReason,
    status: ManualReviewStatus,
    created_at: datetime,
    decision: str | None = None,
    changes: dict[str, Any] | None = None,
    override: str | None = None,
    resolved_by: Employee | None = None,
) -> ManualReviewItem:
    resolution = None
    if status == ManualReviewStatus.resolved:
        resolution = {
            "decision": decision or "confirm",
            "changes": changes or {},
            "comment": "",
            "primary_employee_override": override,
            "final_action": "create_task",
            "case_id": str(case.id),
        }
    item = ManualReviewItem(
        case_id=case.id,
        reason=reason,
        status=status,
        proposed_payload={},
        resolution=resolution,
        resolved_by=resolved_by.id if resolved_by else None,
        resolved_at=created_at if status == ManualReviewStatus.resolved else None,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(item)
    db.flush()
    return item


@pytest.fixture()
def analytics_data(seeded_db: Session, monkeypatch):
    db = seeded_db
    fake_bitrix = FakeBitrix()
    monkeypatch.setattr(analytics_module, "get_bitrix_client", lambda: fake_bitrix)

    romashka = _refs(db)
    lyutik = Company(name="ООО Лютик", slug="lyutik", is_active=True, settings={})
    db.add(lyutik)
    db.flush()
    chat_rom_tg = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    chat_rom_max = db.scalar(
        select(Chat).where(Chat.channel == Channel.max, Chat.external_chat_id == "max-demo-001")
    )
    assert chat_rom_tg is not None and chat_rom_max is not None
    chat_lyu_tg = Chat(
        company_id=lyutik.id, channel=Channel.telegram, external_chat_id="lyutik-tg-1"
    )
    chat_lyu_max = Chat(company_id=lyutik.id, channel=Channel.max, external_chat_id="lyutik-max-1")
    db.add_all([chat_lyu_tg, chat_lyu_max])
    db.flush()

    emp_101 = _employee(db, 101)
    emp_102 = _employee(db, 102)
    emp_103 = _employee(db, 103)
    tracker = _employee(db, 901)
    dep_real = _department(db, "Реализация")
    dep_cons = _department(db, "Консультации")
    dep_other = _department(db, "Прочее")

    case_a = _add_case(
        db,
        company=romashka,
        chat=chat_rom_tg,
        category_code="realizaciya",
        subcategory_code="schet",
        status=CaseStatus.transferred_to_crm,
        message_class=MessageClass.task,
        action=RecommendedAction.create_task,
        created_at=_dt(10),
        transferred_at=_dt(10) + timedelta(seconds=60),
        assignee=emp_101,
        department=dep_real,
    )
    case_b = _add_case(
        db,
        company=romashka,
        chat=chat_rom_max,
        category_code="realizaciya",
        subcategory_code="schet",
        status=CaseStatus.in_progress,
        message_class=MessageClass.task,
        action=RecommendedAction.create_task,
        created_at=_dt(11),
        transferred_at=_dt(11) + timedelta(seconds=120),
        assignee=emp_102,
        department=dep_real,
    )
    case_c = _add_case(
        db,
        company=lyutik,
        chat=chat_lyu_tg,
        category_code="konsultacii",
        subcategory_code="nalogovye",
        status=CaseStatus.error_manual_review,
        message_class=MessageClass.consultation,
        action=RecommendedAction.create_task,
        created_at=_dt(12),
        assignee=emp_103,
        department=dep_cons,
    )
    case_d = _add_case(
        db,
        company=romashka,
        chat=chat_rom_tg,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        status=CaseStatus.closed,
        message_class=MessageClass.informational,
        action=RecommendedAction.no_action,
        created_at=_dt(13),
        assignee=emp_101,
        department=dep_other,
    )
    case_e = _add_case(
        db,
        company=romashka,
        chat=chat_rom_tg,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        status=CaseStatus.transferred_to_crm,
        message_class=MessageClass.task,
        action=RecommendedAction.create_task,
        created_at=_dt(14),
        assignee=emp_101,
        department=dep_other,
    )
    case_f = _add_case(
        db,
        company=lyutik,
        chat=chat_lyu_max,
        category_code="realizaciya",
        subcategory_code="upd",
        status=CaseStatus.closed,
        message_class=MessageClass.consultation,
        action=RecommendedAction.create_task,
        created_at=_dt(15),
        transferred_at=_dt(15) + timedelta(seconds=180),
        assignee=emp_102,
        department=dep_real,
    )

    # Входящие сообщения (и одно исходящее, которое не должно считаться).
    _add_message(db, case_a, created_at=_dt(10))
    _add_message(db, case_a, created_at=_dt(10, 11))
    _add_message(db, case_a, created_at=_dt(10, 12), direction=MessageDirection.outbound)
    _add_message(db, case_b, created_at=_dt(11))
    _add_message(db, case_c, created_at=_dt(12))
    _add_message(db, case_e, created_at=_dt(14))
    _add_message(db, case_f, created_at=_dt(15))

    # Manual review: B — исправление + переопределение исполнителя, C — подтверждение,
    # E — открытая интеграционная ошибка.
    _add_review(
        db,
        case_b,
        reason=ManualReviewReason.low_confidence,
        status=ManualReviewStatus.resolved,
        created_at=_dt(11),
        decision="correct",
        changes={"category_id": {"from": "a", "to": "b"}},
        override=str(emp_101.id),
        resolved_by=tracker,
    )
    _add_review(
        db,
        case_c,
        reason=ManualReviewReason.low_confidence,
        status=ManualReviewStatus.resolved,
        created_at=_dt(12),
        decision="confirm",
        resolved_by=tracker,
    )
    _add_review(
        db,
        case_e,
        reason=ManualReviewReason.integration_error,
        status=ManualReviewStatus.open,
        created_at=_dt(14),
    )

    # Аудит предотвращённых дублей.
    for action, created_at, company_id in (
        ("webhook_duplicate", _dt(10), None),
        ("task_duplicate_prevented", _dt(11), str(romashka.id)),
        ("comment_duplicate_prevented", _dt(12), str(lyutik.id)),
        ("outbound_duplicate_prevented", _dt(15), str(romashka.id)),
    ):
        details = {"company_id": company_id} if company_id else {}
        db.add(
            AuditLog(
                actor_type="system",
                action=action,
                entity_type="test",
                entity_id=str(uuid.uuid4()),
                details=details,
                created_at=created_at,
            )
        )

    # Dead outbox и связанные исходящие.
    outbound_a = OutboundMessage(
        case_id=case_a.id,
        channel=Channel.telegram,
        external_chat_id="tg-demo-001",
        message_type="text",
        text="Подтверждение",
        status="failed",
        idempotency_key=f"outbound:{case_a.id}:confirmation",
    )
    outbound_c = OutboundMessage(
        case_id=case_c.id,
        channel=Channel.telegram,
        external_chat_id="lyutik-tg-1",
        message_type="text",
        text="Уточнение",
        status="failed",
        idempotency_key=f"outbound:{case_c.id}:clarification",
    )
    db.add_all([outbound_a, outbound_c])
    db.flush()
    dead_items = [
        OutboxMessage(
            topic="outbound.send",
            aggregate_type="outbound_message",
            aggregate_id=outbound_a.id,
            idempotency_key=f"dead-1-{uuid.uuid4()}",
            payload={"outbound_message_id": str(outbound_a.id)},
            status=OutboxStatus.dead,
            last_error="WazzupTransientError: timeout",
            created_at=_dt(11),
        ),
        OutboxMessage(
            topic="case.dispatch",
            aggregate_type="case",
            aggregate_id=case_b.id,
            idempotency_key=f"dead-2-{uuid.uuid4()}",
            payload={"case_id": str(case_b.id)},
            status=OutboxStatus.dead,
            last_error="BitrixTransientError: 503",
            created_at=_dt(12),
        ),
        OutboxMessage(
            topic="outbound.send",
            aggregate_type="outbound_message",
            aggregate_id=outbound_c.id,
            idempotency_key=f"dead-3-{uuid.uuid4()}",
            payload={"outbound_message_id": str(outbound_c.id)},
            status=OutboxStatus.dead,
            last_error="WazzupTransientError: timeout",
            created_at=_dt(13),
        ),
    ]
    db.add_all(dead_items)

    # Задачи мок-Битрикса: дубль по UF_AI_CASE_ID у case_b (лишняя одна задача).
    fake_bitrix.tasks = [
        {"id": 1000, "ufFields": {"UF_AI_CASE_ID": str(case_a.id)}},
        {"id": 1001, "ufFields": {"UF_AI_CASE_ID": str(case_b.id)}},
        {"id": 1002, "ufFields": {"UF_AI_CASE_ID": str(case_b.id)}},
    ]
    db.commit()
    return {
        "company_romashka": romashka,
        "company_lyutik": lyutik,
        "case_a": case_a,
        "case_b": case_b,
        "case_c": case_c,
        "case_d": case_d,
        "case_e": case_e,
        "case_f": case_f,
        "emp_101": emp_101,
        "emp_102": emp_102,
        "emp_103": emp_103,
        "dep_real": dep_real,
        "dep_cons": dep_cons,
        "category_real": db.scalar(select(Category).where(Category.code == "realizaciya")),
        "fake_bitrix": fake_bitrix,
    }


def _filters(data: dict[str, Any], **overrides) -> AnalyticsFilters:
    values = {"date_from": DATE_FROM, "date_to": DATE_TO}
    values.update(overrides)
    return AnalyticsFilters(**values)


def test_all_metrics_full_period(analytics_data, seeded_db: Session) -> None:
    metrics = compute_metrics(seeded_db, _filters(analytics_data))
    assert metrics["period"]["date_from"] == DATE_FROM
    assert metrics["period"]["date_to"] == DATE_TO
    assert metrics["period"]["default_applied"] is False

    assert metrics["inbound_messages"]["total"] == 6
    assert metrics["inbound_messages"]["by_channel"] == {"telegram": 4, "max": 2}

    assert metrics["recognized_cases"] == 5  # A, B, C, E, F; D — informational
    assert metrics["auto_processed"]["count"] == 2  # A, F
    assert metrics["auto_processed"]["share"] == pytest.approx(0.4)
    assert metrics["transferred_to_tracker"]["count"] == 3  # B, C, E
    assert metrics["transferred_to_tracker"]["share"] == pytest.approx(0.6)

    assert metrics["classification_accuracy_proxy"]["resolved"] == 2
    assert metrics["classification_accuracy_proxy"]["corrected"] == 1
    assert metrics["classification_accuracy_proxy"]["value"] == pytest.approx(0.5)
    assert "evaluate_classifier" in metrics["classification_accuracy_proxy"]["note"]

    assert metrics["routing_accuracy_proxy"]["resolved"] == 2
    assert metrics["routing_accuracy_proxy"]["corrected"] == 1
    assert metrics["routing_accuracy_proxy"]["value"] == pytest.approx(0.5)

    duplicates = metrics["duplicates_prevented"]
    assert duplicates["total"] == 4
    assert duplicates["by_action"] == {
        "webhook_duplicate": 1,
        "task_duplicate_prevented": 1,
        "comment_duplicate_prevented": 1,
        "outbound_duplicate_prevented": 1,
    }

    assert metrics["duplicates_created"]["available"] is True
    assert metrics["duplicates_created"]["value"] == 1
    assert metrics["duplicates_created"]["duplicate_groups"] == 1

    ttt = metrics["time_to_task"]
    assert ttt["count"] == 3
    assert ttt["avg_seconds"] == pytest.approx(120.0)
    assert ttt["median_seconds"] == pytest.approx(120.0)
    assert ttt["p90_seconds"] == pytest.approx(180.0)

    errors = metrics["integration_errors"]
    assert errors["outbox_dead"] == 3
    assert errors["open_integration_reviews"] == 1
    assert errors["top_reasons"][0] == {
        "topic": "outbound.send",
        "error": "WazzupTransientError: timeout",
        "count": 2,
    }
    assert len(errors["top_reasons"]) == 2

    workload = metrics["workload"]
    assert {item["name"]: item["count"] for item in workload["by_company"]} == {
        "ООО Ромашка": 3,
        "ООО Лютик": 2,
    }
    assert {item["name"]: item["count"] for item in workload["by_department"]} == {
        "Реализация": 3,
        "Консультации": 1,
        "Прочее": 1,
    }
    assert {item["name"]: item["count"] for item in workload["by_employee"]} == {
        "Специалист по реализации": 2,
        "Резервный специалист по реализации": 2,
        "Главный бухгалтер": 1,
    }


def test_company_filter(analytics_data, seeded_db: Session) -> None:
    lyutik = analytics_data["company_lyutik"]
    metrics = compute_metrics(seeded_db, _filters(analytics_data, company_id=lyutik.id))
    assert metrics["inbound_messages"]["total"] == 2
    assert metrics["inbound_messages"]["by_channel"] == {"telegram": 1, "max": 1}
    assert metrics["recognized_cases"] == 2
    assert metrics["auto_processed"]["count"] == 1
    assert metrics["transferred_to_tracker"]["count"] == 1
    assert metrics["classification_accuracy_proxy"]["resolved"] == 1
    assert metrics["classification_accuracy_proxy"]["corrected"] == 0
    assert metrics["classification_accuracy_proxy"]["value"] == pytest.approx(1.0)
    assert metrics["duplicates_prevented"]["total"] == 1
    assert metrics["duplicates_created"]["value"] == 0
    assert metrics["integration_errors"]["outbox_dead"] == 1
    assert metrics["integration_errors"]["open_integration_reviews"] == 0
    assert {item["name"]: item["count"] for item in metrics["workload"]["by_company"]} == {
        "ООО Лютик": 2
    }


def test_channel_filter(analytics_data, seeded_db: Session) -> None:
    metrics = compute_metrics(seeded_db, _filters(analytics_data, channel="max"))
    assert metrics["inbound_messages"]["total"] == 2
    assert metrics["inbound_messages"]["by_channel"] == {"telegram": 0, "max": 2}
    assert metrics["recognized_cases"] == 2  # B, F
    assert {item["name"]: item["count"] for item in metrics["workload"]["by_department"]} == {
        "Реализация": 2
    }


def test_date_period_filter(analytics_data, seeded_db: Session) -> None:
    metrics = compute_metrics(
        seeded_db, _filters(analytics_data, date_from="2020-01-12", date_to="2020-01-14")
    )
    assert metrics["inbound_messages"]["total"] == 2  # C, E
    assert metrics["recognized_cases"] == 2  # C, E (D informational excluded)
    assert metrics["time_to_task"]["count"] == 0
    assert metrics["duplicates_prevented"]["total"] == 1  # comment_duplicate_prevented (12)
    assert metrics["integration_errors"]["outbox_dead"] == 2  # dead-2 (12) and dead-3 (13)
    assert metrics["integration_errors"]["open_integration_reviews"] == 1  # E


def test_department_category_employee_filters(analytics_data, seeded_db: Session) -> None:
    data = analytics_data
    by_department = compute_metrics(seeded_db, _filters(data, department_id=data["dep_real"].id))
    assert by_department["recognized_cases"] == 3  # A, B, F
    assert by_department["auto_processed"]["count"] == 2  # A, F
    assert by_department["inbound_messages"]["total"] == 4  # A2, B, F

    by_category = compute_metrics(seeded_db, _filters(data, category_id=data["category_real"].id))
    assert by_category["recognized_cases"] == 3  # A, B, F
    assert by_category["time_to_task"]["count"] == 3

    by_employee = compute_metrics(seeded_db, _filters(data, employee_id=data["emp_102"].id))
    assert by_employee["recognized_cases"] == 2  # B, F
    assert by_employee["time_to_task"]["count"] == 2
    assert {item["name"]: item["count"] for item in by_employee["workload"]["by_employee"]} == {
        "Резервный специалист по реализации": 2
    }


def test_default_period_last_30_days(analytics_data, seeded_db: Session) -> None:
    # Данные 2020 года заведомо вне последних 30 дней.
    metrics = compute_metrics(seeded_db)
    assert metrics["period"]["default_applied"] is True
    assert metrics["recognized_cases"] == 0
    expected_from = (datetime.now(UTC).date() - timedelta(days=29)).isoformat()
    assert metrics["period"]["date_from"] == expected_from

    # Свежее обращение попадает в период по умолчанию.
    now = datetime.now(UTC)
    company = analytics_data["company_romashka"]
    chat = seeded_db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert chat is not None
    fresh = _add_case(
        seeded_db,
        company=company,
        chat=chat,
        category_code="realizaciya",
        subcategory_code="schet",
        status=CaseStatus.closed,
        message_class=MessageClass.task,
        action=RecommendedAction.create_task,
        created_at=now,
        assignee=analytics_data["emp_101"],
        department=analytics_data["dep_real"],
    )
    _add_message(seeded_db, fresh, created_at=now)
    seeded_db.commit()
    metrics_fresh = compute_metrics(seeded_db)
    assert metrics_fresh["recognized_cases"] == 1
    assert metrics_fresh["auto_processed"]["count"] == 1


def test_exports_csv_and_xlsx(analytics_data, seeded_db: Session) -> None:
    filters = _filters(analytics_data)
    metrics = compute_metrics(seeded_db, filters)

    csv_bytes = export_csv(metrics, filters)
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    text = csv_bytes.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert rows[0] == ["Код", "Показатель", "Значение", "Примечание"]
    values_by_code = {row[0]: row[2] for row in rows if len(row) >= 3}
    assert values_by_code["inbound_messages"] == "6"
    assert values_by_code["recognized_cases"] == "5"
    assert values_by_code["auto_processed"] == "2"
    assert values_by_code["duplicates_prevented"] == "4"
    assert values_by_code["integration_errors.outbox_dead"] == "3"
    assert "ООО Ромашка" in text
    assert "Реализация" in text
    assert "WazzupTransientError" in text

    xlsx_bytes = export_xlsx(metrics, filters)
    assert xlsx_bytes[:2] == b"PK"
    workbook = load_workbook(io.BytesIO(xlsx_bytes))
    assert workbook.sheetnames == ["Сводка", "Нагрузка", "Ошибки"]
    summary = workbook["Сводка"]
    assert summary.cell(row=1, column=1).value == "Код"
    summary_values = {
        summary.cell(row=row_index, column=1).value: summary.cell(row=row_index, column=3).value
        for row_index in range(2, summary.max_row + 1)
    }
    assert summary_values["inbound_messages"] == 6
    assert summary_values["recognized_cases"] == 5
    workload_sheet = workbook["Нагрузка"]
    workload_values = [workload_sheet.cell(row=i, column=3).value for i in range(2, 8)]
    assert "ООО Ромашка" in workload_values
    errors_sheet = workbook["Ошибки"]
    error_values = [errors_sheet.cell(row=i, column=1).value for i in range(1, 5)]
    assert "Ошибки интеграций: outbox dead" in error_values


# ===== Веб-страница и выгрузка =====


def test_analytics_requires_login(api_client) -> None:
    page = api_client.get("/analytics", follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/login"
    export = api_client.get("/analytics/export?format=csv", follow_redirects=False)
    assert export.status_code == 302


@pytest.mark.parametrize(
    ("username", "password"),
    [("admin", "admin"), ("manager", "manager"), ("tracker", "tracker")],
)
def test_analytics_page_access_by_roles(
    api_client, seeded_db, login, username: str, password: str
) -> None:
    login(username, password)
    response = api_client.get("/analytics")
    assert response.status_code == 200
    assert "Аналитика" in response.text
    assert "Входящие сообщения" in response.text
    assert "Выгрузить CSV" in response.text
    assert "Выгрузить XLSX" in response.text
    assert "Авто-обработано" in response.text
    # Активный пункт меню и ссылки на выгрузку с фильтрами.
    assert 'href="/analytics/export?format=csv' in response.text
    assert "bg-slate-700 text-white" in response.text


def test_analytics_page_filters_and_export_links(
    api_client, seeded_db, login, analytics_data
) -> None:
    login("admin", "admin")
    company = analytics_data["company_lyutik"]
    response = api_client.get(
        "/analytics",
        params={
            "date_from": DATE_FROM,
            "date_to": DATE_TO,
            "company_id": str(company.id),
            "channel": "telegram",
        },
    )
    assert response.status_code == 200
    assert "ООО Лютик" in response.text
    assert f"company_id={company.id}" in response.text
    assert "channel=telegram" in response.text
    assert "date_from=2020-01-01" in response.text

    csv_response = api_client.get(
        "/analytics/export",
        params={
            "format": "csv",
            "date_from": DATE_FROM,
            "date_to": DATE_TO,
            "company_id": str(company.id),
        },
    )
    assert csv_response.status_code == 200
    disposition = csv_response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="analytics_')
    assert disposition.endswith('.csv"')
    assert csv_response.content.startswith(b"\xef\xbb\xbf")
    decoded = csv_response.content.decode("utf-8-sig")
    assert "ООО Лютик" in decoded
    assert "company_id" in decoded

    xlsx_response = api_client.get(
        "/analytics/export",
        params={"format": "xlsx", "date_from": DATE_FROM, "date_to": DATE_TO},
    )
    assert xlsx_response.status_code == 200
    assert xlsx_response.headers["content-disposition"].endswith('.xlsx"')
    workbook = load_workbook(io.BytesIO(xlsx_response.content))
    assert workbook.sheetnames == ["Сводка", "Нагрузка", "Ошибки"]

    bad_format = api_client.get("/analytics/export", params={"format": "pdf"})
    assert bad_format.status_code == 400
    missing_format = api_client.get("/analytics/export")
    assert missing_format.status_code == 400
