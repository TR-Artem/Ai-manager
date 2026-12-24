"""SLA с рабочими часами, напоминания, эскалации и синхронизация статусов Bitrix24."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    AuditLog,
    Case,
    Department,
    Employee,
    Notification,
    SystemSetting,
)
from app.models.enums import CaseStatus, NotificationKind
from app.services.audit import record_audit
from app.services.bitrix_client import (
    BitrixError,
    BitrixTransientError,
    get_bitrix_client,
)
from app.services.notifications import get_or_create_notification
from app.services.routing import find_routing_rule

logger = logging.getLogger("app.sla")

DEFAULT_WORKING_HOURS: dict[str, Any] = {
    "timezone": "Europe/Moscow",
    "workdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "holidays": [],
}

VALID_RESULT_ACTIONS = frozenset({"prepared", "sent", "signed", "provided"})
ACTIVE_CASE_STATUSES = (CaseStatus.transferred_to_crm, CaseStatus.in_progress)
SYNC_CASE_STATUSES = (
    CaseStatus.transferred_to_crm,
    CaseStatus.in_progress,
    CaseStatus.done,
)


def default_working_hours() -> dict[str, Any]:
    return {
        "timezone": DEFAULT_WORKING_HOURS["timezone"],
        "workdays": list(DEFAULT_WORKING_HOURS["workdays"]),
        "start": DEFAULT_WORKING_HOURS["start"],
        "end": DEFAULT_WORKING_HOURS["end"],
        "holidays": list(DEFAULT_WORKING_HOURS["holidays"]),
    }


def _parse_time(value: Any) -> time | None:
    if not isinstance(value, str):
        return None
    try:
        return time.fromisoformat(value.strip())
    except ValueError:
        return None


def _normalize_schedule(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    candidate = default_working_hours()
    candidate.update({key: item for key, item in value.items() if key in candidate})

    timezone_name = candidate.get("timezone")
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        return None
    try:
        ZoneInfo(timezone_name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None

    workdays_raw = candidate.get("workdays")
    if not isinstance(workdays_raw, list) or not workdays_raw:
        return None
    workdays: list[int] = []
    for item in workdays_raw:
        if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 7:
            return None
        if item not in workdays:
            workdays.append(item)

    start_time = _parse_time(candidate.get("start"))
    end_time = _parse_time(candidate.get("end"))
    if start_time is None or end_time is None or end_time <= start_time:
        return None

    holidays_raw = candidate.get("holidays", [])
    if holidays_raw is None:
        holidays_raw = []
    if not isinstance(holidays_raw, list):
        return None
    holidays: list[str] = []
    for item in holidays_raw:
        if not isinstance(item, str):
            return None
        try:
            parsed_date = date.fromisoformat(item.strip())
        except ValueError:
            return None
        iso = parsed_date.isoformat()
        if iso not in holidays:
            holidays.append(iso)

    return {
        "timezone": timezone_name.strip(),
        "workdays": sorted(workdays),
        "start": start_time.strftime("%H:%M"),
        "end": end_time.strftime("%H:%M"),
        "holidays": sorted(holidays),
    }


def _schedule_components(
    schedule: dict[str, Any] | None,
) -> tuple[ZoneInfo, set[int], time, time, set[date]]:
    normalized = _normalize_schedule(schedule) or default_working_hours()
    zone = ZoneInfo(normalized["timezone"])
    workdays = {int(item) for item in normalized["workdays"]}
    start_time = _parse_time(normalized["start"]) or time(9, 0)
    end_time = _parse_time(normalized["end"]) or time(18, 0)
    holidays = {date.fromisoformat(item) for item in normalized["holidays"]}
    return zone, workdays, start_time, end_time, holidays


def add_working_minutes(
    start: datetime,
    minutes: int,
    schedule: dict[str, Any] | None,
) -> datetime:
    """Прибавить рабочие минуты с учётом таймзоны, выходных и праздников.

    Результат возвращается в UTC (timezone-aware). Если старт вне рабочего
    интервала, отсчёт начинается с ближайшего рабочего окна.
    """
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if minutes <= 0:
        return start.astimezone(UTC)

    zone, workdays, start_time, end_time, holidays = _schedule_components(schedule)
    current = start.astimezone(zone)
    remaining = timedelta(minutes=int(minutes))

    for _ in range(366 * 50):
        current_date = current.date()
        is_workday = (current_date.weekday() + 1) in workdays and current_date not in holidays
        if is_workday:
            window_start = datetime.combine(current_date, start_time, tzinfo=zone)
            window_end = datetime.combine(current_date, end_time, tzinfo=zone)
            if current < window_start:
                current = window_start
            if current < window_end:
                available = window_end - current
                if remaining <= available:
                    return (current + remaining).astimezone(UTC)
                remaining -= available
                current = window_end
        next_date = current_date + timedelta(days=1)
        current = datetime.combine(next_date, start_time, tzinfo=zone)

    raise RuntimeError("Не удалось рассчитать рабочий срок: слишком большой интервал")


def get_working_hours(db: Session) -> dict[str, Any]:
    """Прочитать рабочие часы из system_settings; при битом значении — fallback."""
    setting = db.get(SystemSetting, "working_hours")
    if setting is None:
        return default_working_hours()
    value = setting.value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            logger.warning("Некорректный JSON в working_hours, использую значения по умолчанию")
            return default_working_hours()
    normalized = _normalize_schedule(value)
    if normalized is None:
        logger.warning("Некорректные working_hours=%r, использую значения по умолчанию", value)
        return default_working_hours()
    return normalized


def _int_setting(db: Session, key: str, default: int, *, minimum: int, maximum: int) -> int:
    setting = db.get(SystemSetting, key)
    if setting is None:
        return default
    value = setting.value
    if isinstance(value, bool):
        logger.warning("Некорректное значение %s=%r, использую %s", key, value, default)
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        logger.warning("Некорректное значение %s=%r, использую %s", key, value, default)
        return default
    if number < minimum or number > maximum:
        logger.warning("Значение %s=%r вне диапазона, использую %s", key, value, default)
        return default
    return number


def get_not_started_reminder_minutes(db: Session) -> int:
    return _int_setting(
        db,
        "sla_not_started_reminder_minutes",
        settings.TASK_NOT_STARTED_REMINDER_MINUTES,
        minimum=0,
        maximum=60 * 24 * 30,
    )


def get_sla_approaching_percent(db: Session) -> int:
    return _int_setting(
        db,
        "sla_approaching_percent",
        settings.SLA_APPROACHING_PERCENT,
        minimum=1,
        maximum=100,
    )


def _task_field(task: dict[str, Any], key: str) -> Any:
    value = task.get(key)
    if value is not None and value != "":
        return value
    for container_key in ("ufFields", "uf_fields"):
        container = task.get(container_key)
        if isinstance(container, dict):
            nested = container.get(key)
            if nested is not None and nested != "":
                return nested
    return value


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "y", "1", "yes", "on", "да"}
    return False


def _bitrix_status(task: dict[str, Any]) -> int | None:
    raw = task.get("status")
    if isinstance(raw, bool):
        return None
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _resolve_assignee(db: Session, case: Case, task: dict[str, Any]) -> Employee | None:
    if case.assignee_employee_id is not None:
        employee = db.get(Employee, case.assignee_employee_id)
        if employee is not None:
            return employee
    responsible = task.get("responsibleId", task.get("RESPONSIBLE_ID"))
    if responsible is not None and not isinstance(responsible, bool):
        try:
            responsible_id = int(responsible)
        except (TypeError, ValueError):
            responsible_id = None
        if responsible_id is not None:
            employee = db.scalar(select(Employee).where(Employee.bitrix_user_id == responsible_id))
            if employee is not None:
                return employee
    if case.category_id is not None:
        rule = find_routing_rule(db, case.company_id, case.category_id, case.subcategory_id)
        if rule is not None:
            for employee_id in (rule.primary_employee_id, rule.backup_employee_id):
                if employee_id is not None:
                    employee = db.get(Employee, employee_id)
                    if employee is not None:
                        return employee
    return None


def _resolve_manager(db: Session, case: Case) -> Employee | None:
    department: Department | None = None
    if case.department_id is not None:
        department = db.get(Department, case.department_id)
    if department is None and case.category_id is not None:
        rule = find_routing_rule(db, case.company_id, case.category_id, case.subcategory_id)
        if rule is not None:
            department = db.get(Department, rule.department_id)
    if department is not None and department.head_employee_id is not None:
        head = db.get(Employee, department.head_employee_id)
        if head is not None and head.is_active:
            return head
    managers = list(
        db.scalars(
            select(Employee).where(Employee.role == "manager", Employee.is_active.is_(True))
        ).all()
    )
    if not managers:
        return None
    for manager in managers:
        if manager.bitrix_user_id == 103:
            return manager
    return managers[0]


def _audit_once(
    db: Session,
    action: str,
    case: Case,
    details: dict[str, Any],
) -> bool:
    existing = db.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.action == action,
            AuditLog.entity_type == "case",
            AuditLog.entity_id == str(case.id),
        )
        .limit(1)
    )
    if existing is not None:
        return False
    record_audit(
        db,
        action,
        entity_type="case",
        entity_id=str(case.id),
        details=details,
    )
    return True


def _notify_or_audit(
    db: Session,
    counters: dict[str, int],
    *,
    case: Case,
    employee: Employee | None,
    kind: NotificationKind,
    payload: dict[str, Any],
    audit_action: str,
    counter_key: str | None = None,
) -> tuple[Notification | None, bool]:
    if employee is None:
        recorded = _audit_once(
            db,
            audit_action,
            case,
            {**payload, "employee_id": None, "skipped_reason": "no_assignee"},
        )
        if recorded and counter_key:
            counters[counter_key] += 1
        return None, recorded
    notification, created = get_or_create_notification(
        db,
        case_id=case.id,
        employee_id=employee.id,
        kind=kind,
        payload=payload,
    )
    if created:
        counters["notifications_created"] += 1
        if counter_key:
            counters[counter_key] += 1
        record_audit(
            db,
            audit_action,
            entity_type="case",
            entity_id=str(case.id),
            details={
                **payload,
                "notification_id": str(notification.id),
                "employee_id": str(employee.id),
                "notification_kind": kind.value,
            },
        )
    return notification, created


def _sync_status_and_result(
    db: Session,
    counters: dict[str, int],
    *,
    case: Case,
    task: dict[str, Any],
    bitrix_status: int | None,
    assignee: Employee | None,
    now: datetime,
) -> None:
    if bitrix_status == 3 and case.status == CaseStatus.transferred_to_crm:
        case.status = CaseStatus.in_progress
        counters["status_synced"] += 1
        record_audit(
            db,
            "task_status_synced",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "task_id": case.bitrix_task_id,
                "bitrix_status": bitrix_status,
                "from_status": CaseStatus.transferred_to_crm.value,
                "to_status": CaseStatus.in_progress.value,
            },
        )

    if bitrix_status != 5:
        return

    if case.status in (CaseStatus.transferred_to_crm, CaseStatus.in_progress):
        raw_action = _task_field(task, "UF_RESULT_ACTION")
        action_value = str(raw_action).strip().lower() if raw_action is not None else ""
        if action_value not in VALID_RESULT_ACTIONS:
            if case.status == CaseStatus.transferred_to_crm:
                case.status = CaseStatus.in_progress
            payload = {
                "task_id": case.bitrix_task_id,
                "bitrix_status": bitrix_status,
                "raw_result_action": raw_action,
                "allowed_result_actions": sorted(VALID_RESULT_ACTIONS),
            }
            _notify_or_audit(
                db,
                counters,
                case=case,
                employee=assignee,
                kind=NotificationKind.result_validation_failed,
                payload=payload,
                audit_action="result_validation_failed",
                counter_key="result_validation_failed",
            )
            return

        case.status = CaseStatus.done
        case.completed_at = case.completed_at or now
        case.result_action = action_value
        counters["completed"] += 1
        record_audit(
            db,
            "task_completed",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "task_id": case.bitrix_task_id,
                "bitrix_status": bitrix_status,
                "result_action": action_value,
            },
        )

    if case.status == CaseStatus.done:
        sent_flag = _is_truthy(_task_field(task, "UF_RESULT_SENT_TO_CLIENT"))
        if sent_flag:
            if case.result_sent_to_client_at is None:
                case.result_sent_to_client_at = now
                counters["result_sent_to_client"] += 1
                record_audit(
                    db,
                    "result_sent_to_client_recorded",
                    entity_type="case",
                    entity_id=str(case.id),
                    details={
                        "task_id": case.bitrix_task_id,
                        "result_sent_to_client_at": now.isoformat(),
                    },
                )
            case.status = CaseStatus.closed
            case.closed_at = now
            counters["closed"] += 1
            record_audit(
                db,
                "task_closed",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "task_id": case.bitrix_task_id,
                    "result_action": case.result_action,
                    "bitrix_status": bitrix_status,
                },
            )
        else:
            _notify_or_audit(
                db,
                counters,
                case=case,
                employee=assignee,
                kind=NotificationKind.result_awaits_sending,
                payload={
                    "task_id": case.bitrix_task_id,
                    "bitrix_status": bitrix_status,
                    "result_action": case.result_action,
                },
                audit_action="result_awaits_sending",
            )


def _check_reminders(
    db: Session,
    counters: dict[str, int],
    *,
    case: Case,
    bitrix_status: int | None,
    assignee: Employee | None,
    now: datetime,
) -> None:
    if case.status not in ACTIVE_CASE_STATUSES:
        return

    transferred_at = case.transferred_at
    if transferred_at is not None and transferred_at.tzinfo is None:
        transferred_at = transferred_at.replace(tzinfo=UTC)

    # 1. Задача не начата.
    if transferred_at is not None and (
        case.status == CaseStatus.transferred_to_crm or bitrix_status == 2
    ):
        reminder_minutes = get_not_started_reminder_minutes(db)
        reminder_at = transferred_at + timedelta(minutes=reminder_minutes)
        if now >= reminder_at:
            _notify_or_audit(
                db,
                counters,
                case=case,
                employee=assignee,
                kind=NotificationKind.reminder_not_started,
                payload={
                    "transferred_at": transferred_at.isoformat(),
                    "reminder_minutes": reminder_minutes,
                    "bitrix_status": bitrix_status,
                },
                audit_action="assignee_reminder_sent",
                counter_key="reminder_not_started",
            )

    if transferred_at is None or case.sla_due_at is None:
        return
    sla_due_at = case.sla_due_at
    if sla_due_at.tzinfo is None:
        sla_due_at = sla_due_at.replace(tzinfo=UTC)

    # 2. Приближается SLA (только пока срок ещё не нарушен).
    if now <= sla_due_at:
        percent = get_sla_approaching_percent(db)
        total = sla_due_at - transferred_at
        if total > timedelta(0):
            approach_at = transferred_at + total * (percent / 100.0)
        else:
            approach_at = transferred_at
        if now >= approach_at:
            _notify_or_audit(
                db,
                counters,
                case=case,
                employee=assignee,
                kind=NotificationKind.sla_approaching,
                payload={
                    "sla_due_at": sla_due_at.isoformat(),
                    "transferred_at": transferred_at.isoformat(),
                    "percent": percent,
                    "approach_at": approach_at.isoformat(),
                },
                audit_action="sla_approaching_notified",
                counter_key="sla_approaching",
            )

    # 3. SLA нарушен + эскалация руководителю.
    if now > sla_due_at:
        payload = {
            "sla_due_at": sla_due_at.isoformat(),
            "transferred_at": transferred_at.isoformat(),
            "overdue_seconds": int((now - sla_due_at).total_seconds()),
            "bitrix_status": bitrix_status,
        }
        _notify_or_audit(
            db,
            counters,
            case=case,
            employee=assignee,
            kind=NotificationKind.sla_violated,
            payload=payload,
            audit_action="sla_violated",
            counter_key="sla_violated",
        )
        manager = _resolve_manager(db, case)
        _notify_or_audit(
            db,
            counters,
            case=case,
            employee=manager,
            kind=NotificationKind.manager_escalation,
            payload={
                **payload,
                "assignee_employee_id": str(assignee.id) if assignee is not None else None,
                "department_id": str(case.department_id) if case.department_id else None,
            },
            audit_action="manager_escalated",
            counter_key="manager_escalation",
        )


def _process_case(
    db: Session,
    counters: dict[str, int],
    *,
    case: Case,
    task: dict[str, Any],
    now: datetime,
) -> None:
    bitrix_status = _bitrix_status(task)
    assignee = _resolve_assignee(db, case, task)
    _sync_status_and_result(
        db,
        counters,
        case=case,
        task=task,
        bitrix_status=bitrix_status,
        assignee=assignee,
        now=now,
    )
    _check_reminders(
        db,
        counters,
        case=case,
        bitrix_status=bitrix_status,
        assignee=assignee,
        now=now,
    )


def run_sla_and_sync(db: Session, now: datetime | None = None) -> dict[str, int]:
    """Синхронизировать статусы задач Bitrix24, проверить SLA и напоминания.

    Идемпотентна: повторный запуск не создаёт дубли уведомлений и не повторяет
    аудит-события переходов. Ошибки Bitrix по одному кейсу не прерывают прогон.
    """
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    counters: dict[str, int] = {
        "cases_checked": 0,
        "status_synced": 0,
        "completed": 0,
        "closed": 0,
        "result_validation_failed": 0,
        "result_sent_to_client": 0,
        "reminder_not_started": 0,
        "sla_approaching": 0,
        "sla_violated": 0,
        "manager_escalation": 0,
        "notifications_created": 0,
        "errors": 0,
    }

    cases = list(
        db.scalars(
            select(Case)
            .where(
                Case.bitrix_task_id.is_not(None),
                Case.status.in_(SYNC_CASE_STATUSES),
            )
            .order_by(Case.created_at, Case.id)
        ).all()
    )
    if not cases:
        return counters

    client = get_bitrix_client()
    for case in cases:
        counters["cases_checked"] += 1
        try:
            task = client.get_task(case.bitrix_task_id)
        except BitrixError as exc:
            transient = isinstance(exc, BitrixTransientError)
            logger.warning(
                "SLA: не удалось получить задачу %s кейса %s: %s",
                case.bitrix_task_id,
                case.id,
                exc,
            )
            record_audit(
                db,
                "sla_sync_error",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "task_id": case.bitrix_task_id,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "transient": transient,
                    "bitrix_code": getattr(exc, "code", None),
                    "status_code": getattr(exc, "status_code", None),
                },
            )
            counters["errors"] += 1
            db.commit()
            continue
        except Exception as exc:  # noqa: BLE001 — ошибка одного кейса не ломает прогон
            logger.exception(
                "SLA: неожиданная ошибка получения задачи %s кейса %s", case.bitrix_task_id, case.id
            )
            record_audit(
                db,
                "sla_sync_error",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "task_id": case.bitrix_task_id,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "transient": False,
                },
            )
            counters["errors"] += 1
            db.commit()
            continue

        if not isinstance(task, dict):
            logger.warning(
                "SLA: Bitrix вернул некорректную задачу для кейса %s (task=%s)",
                case.id,
                case.bitrix_task_id,
            )
            record_audit(
                db,
                "sla_sync_error",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "task_id": case.bitrix_task_id,
                    "error": "invalid_task_payload",
                    "transient": False,
                },
            )
            counters["errors"] += 1
            db.commit()
            continue

        try:
            _process_case(db, counters, case=case, task=task, now=current)
            db.commit()
        except Exception as exc:  # noqa: BLE001 — ошибка одного кейса не ломает прогон
            logger.exception("SLA: ошибка обработки кейса %s", case.id)
            db.rollback()
            counters["errors"] += 1
            try:
                record_audit(
                    db,
                    "sla_sync_error",
                    entity_type="case",
                    entity_id=str(case.id),
                    details={
                        "task_id": case.bitrix_task_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                        "transient": False,
                    },
                )
                db.commit()
            except Exception:  # noqa: BLE001
                logger.exception("SLA: не удалось записать sla_sync_error для кейса %s", case.id)
                db.rollback()

    logger.info("SLA-прогон завершён: %s", counters)
    return counters


__all__ = [
    "DEFAULT_WORKING_HOURS",
    "VALID_RESULT_ACTIONS",
    "add_working_minutes",
    "default_working_hours",
    "get_not_started_reminder_minutes",
    "get_sla_approaching_percent",
    "get_working_hours",
    "run_sla_and_sync",
]
