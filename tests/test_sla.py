"""Тесты SLA с рабочими часами, уведомлений, синхронизации Bitrix24 и эскалаций."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.dispatch as dispatch_module
import app.services.sla as sla_module
from app.models import (
    AuditLog,
    Case,
    Category,
    Chat,
    Company,
    Department,
    Employee,
    ManualReviewItem,
    Notification,
    RawEvent,
    SystemSetting,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    ManualReviewReason,
    MessageClass,
    RecommendedAction,
    Urgency,
)
from app.services.bitrix_client import (
    BitrixPermanentError,
    BitrixTransientError,
)
from app.services.dispatch import dispatch_case
from app.services.notifications import create_notification
from app.services.sla import (
    add_working_minutes,
    get_working_hours,
    run_sla_and_sync,
)

SCHEDULE = {
    "timezone": "Europe/Moscow",
    "workdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "holidays": [],
}


class FakeBitrix:
    def __init__(self) -> None:
        self.tasks: dict[int, dict[str, Any]] = {}
        self.next_task_id = 1000
        self.errors: dict[int, Exception] = {}
        self.add_calls: list[dict[str, Any]] = []

    def add_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        self.add_calls.append(fields)
        task_id = self.next_task_id
        self.next_task_id += 1
        task = {
            "id": task_id,
            "title": fields.get("TITLE"),
            "description": fields.get("DESCRIPTION"),
            "responsibleId": fields.get("RESPONSIBLE_ID"),
            "createdBy": fields.get("CREATED_BY"),
            "deadline": fields.get("DEADLINE"),
            "priority": fields.get("PRIORITY", 1),
            "status": 2,
            "tags": list(fields.get("TAGS") or []),
            "ufCrmTask": list(fields.get("UF_CRM_TASK") or []),
            "ufFields": {
                key: value
                for key, value in fields.items()
                if key.startswith("UF_") and key != "UF_CRM_TASK"
            },
        }
        self.tasks[task_id] = task
        return task

    def list_tasks(
        self,
        filters: dict[str, Any] | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        result = []
        for task in self.tasks.values():
            matches = True
            for key, value in (filters or {}).items():
                if key.startswith("UF_"):
                    matches = matches and str(task["ufFields"].get(key)) == str(value)
            if matches:
                result.append(task)
        return result[offset : offset + limit]

    def get_task(self, task_id: int | str) -> dict[str, Any]:
        task_id_int = int(task_id)
        if task_id_int in self.errors:
            raise self.errors[task_id_int]
        if task_id_int not in self.tasks:
            raise BitrixPermanentError("TASK_NOT_FOUND", code="TASK_NOT_FOUND", status_code=404)
        return self.tasks[task_id_int]

    def seed_task(
        self,
        task_id: int,
        *,
        status: int = 2,
        uf_fields: dict[str, Any] | None = None,
        responsible_id: int = 101,
    ) -> dict[str, Any]:
        task = {
            "id": task_id,
            "title": "Тестовая задача",
            "description": "Описание",
            "responsibleId": responsible_id,
            "createdBy": 900,
            "deadline": None,
            "priority": 1,
            "status": status,
            "tags": [],
            "ufCrmTask": [],
            "ufFields": dict(uf_fields or {}),
        }
        self.tasks[task_id] = task
        return task


@pytest.fixture()
def fake_bitrix(monkeypatch) -> FakeBitrix:
    fake = FakeBitrix()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake)
    monkeypatch.setattr(sla_module, "get_bitrix_client", lambda: fake)
    return fake


def _refs(db: Session):
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    category = db.scalar(select(Category).where(Category.code == "realizaciya"))
    assert company is not None and category is not None
    from app.models import Subcategory  # локальный импорт, чтобы не раздувать шапку

    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "schet"
        )
    )
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert subcategory is not None and chat is not None
    return company, category, subcategory, chat


def _employee(db: Session, bitrix_user_id: int) -> Employee:
    employee = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
    assert employee is not None
    return employee


def _make_case(
    db: Session,
    *,
    status: CaseStatus = CaseStatus.classified,
    message_class: MessageClass = MessageClass.task,
    action: RecommendedAction = RecommendedAction.create_task,
    bitrix_task_id: int | None = None,
    assignee_bitrix_id: int | None = None,
    department_name: str | None = "Реализация",
    transferred_at: datetime | None = None,
    sla_due_at: datetime | None = None,
    category_code: str = "realizaciya",
    subcategory_code: str = "schet",
) -> Case:
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    category = db.scalar(select(Category).where(Category.code == category_code))
    assert category is not None
    from app.models import Subcategory

    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == subcategory_code
        )
    )
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert subcategory is not None and chat is not None
    assignee = _employee(db, assignee_bitrix_id) if assignee_bitrix_id is not None else None
    department = (
        db.scalar(select(Department).where(Department.name == department_name))
        if department_name
        else None
    )
    now = datetime.now(UTC)
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=status,
        message_class=message_class,
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary="Клиент просит выставить счёт",
        required_data=["amount", "counterparty", "basis"],
        missing_data=[],
        urgency=Urgency.normal,
        confidence=0.95,
        recommended_action=action,
        reason="Явная просьба выставить счёт",
        classifier_version="classifier_v1",
        first_message_at=now,
        classified_at=now,
        bitrix_task_id=bitrix_task_id,
        transferred_at=transferred_at,
        sla_due_at=sla_due_at,
        assignee_employee_id=assignee.id if assignee else None,
        department_id=department.id if department else None,
    )
    db.add(case)
    db.flush()
    raw_event = RawEvent(
        idempotency_key=f"key-{uuid.uuid4()}",
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"ext-{uuid.uuid4()}",
        payload={},
        status=EventStatus.processed,
    )
    db.add(raw_event)
    db.flush()
    from app.models import CaseMessage, InboundMessage
    from app.models.enums import MessageDirection

    message = InboundMessage(
        raw_event_id=raw_event.id,
        case_id=case.id,
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"msg-{uuid.uuid4().hex[:10]}",
        author_name="Иван",
        direction=MessageDirection.inbound,
        message_type="text",
        processing_status="classified",
        text="Выставите счёт на оплату, сумма 10000, контрагент ООО Ромашка",
        sent_at=now,
    )
    db.add(message)
    db.flush()
    db.add(CaseMessage(case_id=case.id, message_id=message.id))
    db.commit()
    db.refresh(case)
    return case


def _notifications(db: Session, case_id: uuid.UUID) -> list[Notification]:
    return list(
        db.scalars(
            select(Notification)
            .where(Notification.case_id == case_id)
            .order_by(Notification.created_at, Notification.id)
        ).all()
    )


def _audit_actions(db: Session, entity_id: uuid.UUID | str) -> list[str]:
    return list(
        db.scalars(select(AuditLog.action).where(AuditLog.entity_id == str(entity_id))).all()
    )


# ===== Рабочие часы =====


def test_add_working_minutes_inside_workday() -> None:
    # Понедельник 10:00 МСК (07:00 UTC) + 120 минут = 12:00 МСК (09:00 UTC).
    start = datetime(2026, 1, 5, 7, 0, tzinfo=UTC)
    result = add_working_minutes(start, 120, SCHEDULE)
    assert result == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def test_add_working_minutes_crosses_evening_to_next_day() -> None:
    # Понедельник 17:00 МСК + 120 минут = 60 до 18:00 + 60 во вторник с 09:00.
    start = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
    result = add_working_minutes(start, 120, SCHEDULE)
    assert result == datetime(2026, 1, 6, 7, 0, tzinfo=UTC)  # вторник 10:00 МСК


def test_add_working_minutes_skips_weekend() -> None:
    # Пятница 17:30 МСК + 60 минут = 30 до 18:00 + 30 в понедельник 09:00.
    start = datetime(2026, 1, 9, 14, 30, tzinfo=UTC)
    result = add_working_minutes(start, 60, SCHEDULE)
    assert result == datetime(2026, 1, 12, 6, 30, tzinfo=UTC)  # понедельник 09:30 МСК


def test_add_working_minutes_skips_holiday() -> None:
    schedule = {**SCHEDULE, "holidays": ["2026-01-05"]}
    # Понедельник 5 января — праздник; отсчёт с вторника 09:00 МСК + 60 → 10:00 МСК.
    start = datetime(2026, 1, 5, 7, 0, tzinfo=UTC)
    result = add_working_minutes(start, 60, schedule)
    assert result == datetime(2026, 1, 6, 7, 0, tzinfo=UTC)


def test_add_working_minutes_start_outside_window() -> None:
    # Суббота 12:00 МСК + 60 минут → понедельник 10:00 МСК.
    weekend_start = datetime(2026, 1, 10, 9, 0, tzinfo=UTC)
    assert add_working_minutes(weekend_start, 60, SCHEDULE) == datetime(
        2026, 1, 12, 7, 0, tzinfo=UTC
    )
    # Понедельник 07:00 МСК + 30 минут → 09:30 МСК.
    early_start = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
    assert add_working_minutes(early_start, 30, SCHEDULE) == datetime(2026, 1, 5, 6, 30, tzinfo=UTC)


def test_add_working_minutes_exact_end_of_day() -> None:
    # Понедельник 17:00 МСК + 60 минут = ровно 18:00 МСК.
    start = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
    assert add_working_minutes(start, 60, SCHEDULE) == datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
    # Ещё одна минута переносится на вторник 09:01 МСК.
    assert add_working_minutes(start, 61, SCHEDULE) == datetime(2026, 1, 6, 6, 1, tzinfo=UTC)


def test_get_working_hours_default_custom_and_broken(seeded_db: Session) -> None:
    assert get_working_hours(seeded_db) == SCHEDULE

    setting = seeded_db.get(SystemSetting, "working_hours")
    assert setting is not None
    setting.value = {
        "timezone": "Asia/Yekaterinburg",
        "workdays": [1, 2, 3, 4, 5, 6],
        "start": "10:00",
        "end": "19:00",
        "holidays": ["2026-01-01"],
    }
    seeded_db.commit()
    custom = get_working_hours(seeded_db)
    assert custom["timezone"] == "Asia/Yekaterinburg"
    assert custom["workdays"] == [1, 2, 3, 4, 5, 6]
    assert custom["start"] == "10:00"

    setting.value = "broken-json"
    seeded_db.commit()
    assert get_working_hours(seeded_db) == SCHEDULE

    setting.value = {"timezone": "Invalid/Zone", "workdays": []}
    seeded_db.commit()
    assert get_working_hours(seeded_db) == SCHEDULE


# ===== Создание задачи и assignee_notified =====


def test_dispatch_create_task_uses_working_hours_and_notifies_assignee(
    seeded_db: Session, fake_bitrix: FakeBitrix, monkeypatch
) -> None:
    # Понедельник 17:00 МСК; SLA 120 минут → вторник 10:00 МСК (07:00 UTC).
    fixed_now = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
    monkeypatch.setattr(dispatch_module, "_utcnow", lambda: fixed_now)
    case = _make_case(seeded_db, status=CaseStatus.classified)
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)

    assert case.status == CaseStatus.transferred_to_crm
    assert case.sla_due_at == datetime(2026, 1, 6, 7, 0, tzinfo=UTC)
    assert case.transferred_at == fixed_now
    employee = _employee(seeded_db, 101)
    department = seeded_db.scalar(select(Department).where(Department.name == "Реализация"))
    assert department is not None
    assert case.assignee_employee_id == employee.id
    assert case.department_id == department.id

    task = next(iter(fake_bitrix.tasks.values()))
    assert task["deadline"] == case.sla_due_at.isoformat()
    assert task["responsibleId"] == 101

    notifications = _notifications(seeded_db, case.id)
    assert [item.kind for item in notifications] == ["assignee_notified"]
    assert notifications[0].employee_id == employee.id
    assert notifications[0].payload["task_id"] == task["id"]
    actions = _audit_actions(seeded_db, case.id)
    assert "assignee_notified" in actions
    assert "task_created" in actions

    # Повторный dispatch не создаёт вторую задачу/уведомление/аудит.
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    assert len(fake_bitrix.tasks) == 1
    assert len(_notifications(seeded_db, case.id)) == 1
    assert _audit_actions(seeded_db, case.id).count("assignee_notified") == 1


# ===== Напоминания и эскалации =====


def _make_task_case(
    db: Session,
    fake: FakeBitrix,
    *,
    now: datetime,
    task_status: int = 2,
    case_status: CaseStatus = CaseStatus.transferred_to_crm,
    transferred_ago: timedelta = timedelta(minutes=10),
    sla_in: timedelta = timedelta(minutes=120),
    uf_fields: dict[str, Any] | None = None,
    task_id: int = 5000,
    assignee_bitrix_id: int | None = 101,
) -> tuple[Case, dict[str, Any]]:
    transferred_at = now - transferred_ago
    sla_due_at = now + sla_in
    task = fake.seed_task(task_id, status=task_status, uf_fields=uf_fields, responsible_id=101)
    case = _make_case(
        db,
        status=case_status,
        bitrix_task_id=task_id,
        assignee_bitrix_id=assignee_bitrix_id,
        transferred_at=transferred_at,
        sla_due_at=sla_due_at,
    )
    return case, task


def test_reminder_not_started_created_once(seeded_db: Session, fake_bitrix: FakeBitrix) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=2,
        case_status=CaseStatus.transferred_to_crm,
        transferred_ago=timedelta(minutes=31),
        sla_in=timedelta(minutes=120),
        task_id=5101,
    )
    counters = run_sla_and_sync(seeded_db, now=now)
    assert counters["reminder_not_started"] == 1
    kinds = [item.kind for item in _notifications(seeded_db, case.id)]
    assert kinds == ["reminder_not_started"]
    assert "assignee_reminder_sent" in _audit_actions(seeded_db, case.id)

    counters_again = run_sla_and_sync(seeded_db, now=now + timedelta(seconds=1))
    assert counters_again["reminder_not_started"] == 0
    assert counters_again["notifications_created"] == 0
    assert len(_notifications(seeded_db, case.id)) == 1


def test_sla_approaching_created_once_and_status_3_sync(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=3,
        case_status=CaseStatus.transferred_to_crm,
        transferred_ago=timedelta(minutes=90),
        sla_in=timedelta(minutes=10),
        task_id=5102,
    )
    counters = run_sla_and_sync(seeded_db, now=now)
    seeded_db.refresh(case)
    assert case.status == CaseStatus.in_progress
    assert counters["status_synced"] == 1
    assert counters["sla_approaching"] == 1
    kinds = [item.kind for item in _notifications(seeded_db, case.id)]
    assert kinds == ["sla_approaching"]
    actions = _audit_actions(seeded_db, case.id)
    assert "task_status_synced" in actions

    counters_again = run_sla_and_sync(seeded_db, now=now + timedelta(seconds=1))
    assert counters_again["status_synced"] == 0
    assert counters_again["sla_approaching"] == 0
    assert len(_notifications(seeded_db, case.id)) == 1


def test_sla_violated_and_manager_escalation_once(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=3,
        case_status=CaseStatus.in_progress,
        transferred_ago=timedelta(hours=2),
        sla_in=timedelta(hours=-1),
        task_id=5103,
    )
    counters = run_sla_and_sync(seeded_db, now=now)
    assert counters["sla_violated"] == 1
    assert counters["manager_escalation"] == 1
    notifications = _notifications(seeded_db, case.id)
    by_kind = {item.kind: item for item in notifications}
    assert set(by_kind) == {"sla_violated", "manager_escalation"}
    assignee = _employee(seeded_db, 101)
    manager = _employee(seeded_db, 103)
    assert by_kind["sla_violated"].employee_id == assignee.id
    assert by_kind["manager_escalation"].employee_id == manager.id
    actions = _audit_actions(seeded_db, case.id)
    assert "sla_violated" in actions
    assert "manager_escalated" in actions

    counters_again = run_sla_and_sync(seeded_db, now=now + timedelta(seconds=5))
    assert counters_again["sla_violated"] == 0
    assert counters_again["manager_escalation"] == 0
    assert len(_notifications(seeded_db, case.id)) == 2


def test_task_status_5_without_result_action_stays_in_progress(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=5,
        case_status=CaseStatus.in_progress,
        task_id=5104,
    )
    counters = run_sla_and_sync(seeded_db, now=now)
    seeded_db.refresh(case)
    assert case.status == CaseStatus.in_progress
    assert case.completed_at is None
    assert counters["result_validation_failed"] == 1
    notifications = _notifications(seeded_db, case.id)
    assert [item.kind for item in notifications] == ["result_validation_failed"]
    assert notifications[0].employee_id == _employee(seeded_db, 101).id
    actions = _audit_actions(seeded_db, case.id)
    assert "result_validation_failed" in actions
    assert "task_completed" not in actions

    counters_again = run_sla_and_sync(seeded_db, now=now + timedelta(minutes=1))
    assert counters_again["result_validation_failed"] == 0
    assert len(_notifications(seeded_db, case.id)) == 1


def test_task_status_5_with_prepared_result_and_sent_flag_closes_case(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    case, task = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=5,
        case_status=CaseStatus.in_progress,
        uf_fields={"UF_RESULT_ACTION": "prepared"},
        task_id=5105,
    )
    counters = run_sla_and_sync(seeded_db, now=now)
    seeded_db.refresh(case)
    assert case.status == CaseStatus.done
    assert case.result_action == "prepared"
    assert case.completed_at is not None
    assert case.result_sent_to_client_at is None
    assert counters["completed"] == 1
    notifications = _notifications(seeded_db, case.id)
    assert [item.kind for item in notifications] == ["result_awaits_sending"]
    assert not any(item.kind == "result_validation_failed" for item in notifications)
    actions = _audit_actions(seeded_db, case.id)
    assert "task_completed" in actions
    assert "result_validation_failed" not in actions

    # Повторный прогон не плодит уведомления.
    already = run_sla_and_sync(seeded_db, now=now + timedelta(minutes=1))
    assert already["completed"] == 0
    assert already["notifications_created"] == 0
    assert len(_notifications(seeded_db, case.id)) == 1

    # Клиенту отправили результат → кейс закрывается, фиксируется время отправки.
    task["ufFields"]["UF_RESULT_SENT_TO_CLIENT"] = True
    sent_at = now + timedelta(minutes=5)
    counters_sent = run_sla_and_sync(seeded_db, now=sent_at)
    seeded_db.refresh(case)
    assert case.status == CaseStatus.closed
    assert case.closed_at is not None
    assert case.result_sent_to_client_at == sent_at
    assert counters_sent["result_sent_to_client"] == 1
    assert counters_sent["closed"] == 1
    actions = _audit_actions(seeded_db, case.id)
    assert "result_sent_to_client_recorded" in actions

    closed_again = run_sla_and_sync(seeded_db, now=sent_at + timedelta(minutes=1))
    assert closed_again["closed"] == 0
    assert closed_again["cases_checked"] == 0


def test_bitrix_error_on_one_case_does_not_break_others(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    now = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    broken_case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=3,
        case_status=CaseStatus.transferred_to_crm,
        task_id=5201,
    )
    healthy_case, _ = _make_task_case(
        seeded_db,
        fake_bitrix,
        now=now,
        task_status=3,
        case_status=CaseStatus.transferred_to_crm,
        task_id=5202,
    )
    fake_bitrix.errors[5201] = BitrixTransientError("Bitrix timeout", status_code=503)
    counters = run_sla_and_sync(seeded_db, now=now)
    assert counters["errors"] == 1
    assert counters["status_synced"] == 1
    seeded_db.refresh(broken_case)
    seeded_db.refresh(healthy_case)
    assert broken_case.status == CaseStatus.transferred_to_crm
    assert healthy_case.status == CaseStatus.in_progress
    error_audits = list(
        seeded_db.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == str(broken_case.id),
                AuditLog.action == "sla_sync_error",
            )
        ).all()
    )
    assert len(error_audits) == 1
    assert error_audits[0].details["transient"] is True


# ===== Качество, kill switch, дедупликация уведомлений =====


def test_claim_creates_quality_control_notification(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    case = _make_case(
        seeded_db,
        status=CaseStatus.classified,
        message_class=MessageClass.claim,
        action=RecommendedAction.escalate_human,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        department_name="Прочее",
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()

    review = seeded_db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.case_id == case.id,
            ManualReviewItem.reason == ManualReviewReason.claim_high_risk,
        )
    )
    assert review is not None
    notifications = _notifications(seeded_db, case.id)
    assert [item.kind for item in notifications] == ["quality_control"]
    assert notifications[0].payload["reason"] == "claim"
    manager = _employee(seeded_db, 103)
    assert notifications[0].employee_id == manager.id
    assert "quality_control_created" in _audit_actions(seeded_db, case.id)


def test_repeat_status_question_creates_repeat_question_notification(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    related = _make_case(
        seeded_db,
        status=CaseStatus.transferred_to_crm,
        bitrix_task_id=5301,
        assignee_bitrix_id=101,
        transferred_at=datetime.now(UTC) - timedelta(minutes=5),
        sla_due_at=datetime.now(UTC) + timedelta(hours=2),
    )
    fake_bitrix.seed_task(5301, status=3, responsible_id=101)
    clarification = _make_case(
        seeded_db,
        status=CaseStatus.classified,
        message_class=MessageClass.clarification,
        action=RecommendedAction.append_to_case,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        department_name="Прочее",
    )
    clarification.related_case_id = related.id
    seeded_db.commit()

    dispatch_case(seeded_db, clarification.id)
    seeded_db.commit()
    seeded_db.refresh(clarification)
    assert clarification.status == CaseStatus.closed
    assert clarification.result_action == "status_reported"
    notifications = _notifications(seeded_db, clarification.id)
    assert [item.kind for item in notifications] == ["repeat_question"]
    assert notifications[0].payload["reason"] == "repeat_question"
    assert notifications[0].payload["related_case_id"] == str(related.id)
    assert notifications[0].employee_id == _employee(seeded_db, 101).id
    assert "repeat_question_created" in _audit_actions(seeded_db, clarification.id)


def test_kill_switch_blocks_auto_dispatch_but_manual_force_works(
    seeded_db: Session, fake_bitrix: FakeBitrix
) -> None:
    setting = seeded_db.get(SystemSetting, "automation_enabled")
    assert setting is not None
    setting.value = False
    seeded_db.commit()

    case = _make_case(seeded_db, status=CaseStatus.classified)
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.error_manual_review
    assert fake_bitrix.add_calls == []
    review = seeded_db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.case_id == case.id,
            ManualReviewItem.reason == ManualReviewReason.other,
        )
    )
    assert review is not None
    assert review.proposed_payload["reason"] == "automation_disabled"
    assert _notifications(seeded_db, case.id) == []

    # Ручное подтверждение трекером (force_action) выполняется и при выключенной автоматизации.
    case.status = CaseStatus.classified
    seeded_db.commit()
    dispatch_case(seeded_db, case.id, force_action="create_task")
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.transferred_to_crm
    assert len(fake_bitrix.add_calls) == 1
    assert [item.kind for item in _notifications(seeded_db, case.id)] == ["assignee_notified"]


def test_create_notification_deduplicates_and_audits(seeded_db: Session) -> None:
    case = _make_case(seeded_db)
    employee = _employee(seeded_db, 101)
    first = create_notification(
        seeded_db,
        case_id=case.id,
        employee_id=employee.id,
        kind="other",
        payload={"test": 1},
    )
    second = create_notification(
        seeded_db,
        case_id=case.id,
        employee_id=employee.id,
        kind="other",
        payload={"test": 2},
    )
    seeded_db.commit()
    assert first.id == second.id
    assert len(_notifications(seeded_db, case.id)) == 1
    actions = list(seeded_db.scalars(select(AuditLog.action)).all())
    assert actions.count("notification_created") == 1
    assert actions.count("notification_duplicate") == 1
