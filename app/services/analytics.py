"""Аналитика по ТЗ р. 19: метрики, фильтры, выгрузка CSV/XLSX."""

from __future__ import annotations

import csv
import io
import math
import statistics
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    Case,
    Chat,
    Company,
    Department,
    Employee,
    InboundMessage,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    MessageDirection,
    OutboxStatus,
    RecommendedAction,
)
from app.services.bitrix_client import get_bitrix_client

DUPLICATE_PREVENTED_ACTIONS = (
    "webhook_duplicate",
    "task_duplicate_prevented",
    "comment_duplicate_prevented",
    "outbound_duplicate_prevented",
)
AUTO_PROCESSED_STATUSES = (
    CaseStatus.transferred_to_crm,
    CaseStatus.in_progress,
    CaseStatus.done,
    CaseStatus.closed,
)
ROUTING_CHANGE_KEYS = frozenset(
    {"category_id", "subcategory_id", "message_class", "recommended_action"}
)


@dataclass(frozen=True)
class AnalyticsFilters:
    date_from: date | None = None
    date_to: date | None = None
    company_id: uuid.UUID | None = None
    channel: str | None = None
    department_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    employee_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "date_from", _parse_date(self.date_from))
        object.__setattr__(self, "date_to", _parse_date(self.date_to))
        object.__setattr__(self, "company_id", _parse_uuid(self.company_id))
        object.__setattr__(self, "channel", _parse_channel(self.channel))
        object.__setattr__(self, "department_id", _parse_uuid(self.department_id))
        object.__setattr__(self, "category_id", _parse_uuid(self.category_id))
        object.__setattr__(self, "employee_id", _parse_uuid(self.employee_id))

    def resolved_period(self) -> tuple[datetime | None, datetime | None, bool]:
        """Вернуть (start UTC, end UTC exclusive, default_applied)."""
        date_from = self.date_from
        date_to = self.date_to
        default_applied = False
        if date_from is None and date_to is None:
            date_to = datetime.now(UTC).date()
            date_from = date_to - timedelta(days=29)
            default_applied = True
        start = datetime.combine(date_from, time.min, tzinfo=UTC) if date_from else None
        end = (
            datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC) if date_to else None
        )
        return start, end, default_applied

    def has_case_filters(self) -> bool:
        return any(
            value is not None
            for value in (
                self.company_id,
                self.channel,
                self.department_id,
                self.category_id,
                self.employee_id,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "date_from": self.date_from.isoformat() if self.date_from else None,
            "date_to": self.date_to.isoformat() if self.date_to else None,
            "company_id": str(self.company_id) if self.company_id else None,
            "channel": self.channel,
            "department_id": str(self.department_id) if self.department_id else None,
            "category_id": str(self.category_id) if self.category_id else None,
            "employee_id": str(self.employee_id) if self.employee_id else None,
        }


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, TypeError):
        return None


def _parse_channel(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        return Channel(str(value).strip().lower()).value
    except ValueError:
        return None


def parse_filters(
    *,
    date_from: Any = None,
    date_to: Any = None,
    company_id: Any = None,
    channel: Any = None,
    department_id: Any = None,
    category_id: Any = None,
    employee_id: Any = None,
) -> AnalyticsFilters:
    """Разобрать параметры фильтров (некорректные значения игнорируются)."""
    return AnalyticsFilters(
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        company_id=_parse_uuid(company_id),
        channel=_parse_channel(channel),
        department_id=_parse_uuid(department_id),
        category_id=_parse_uuid(category_id),
        employee_id=_parse_uuid(employee_id),
    )


def _case_conditions(
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
) -> list[Any]:
    conditions: list[Any] = []
    case_date = func.coalesce(Case.first_message_at, Case.created_at)
    if start is not None:
        conditions.append(case_date >= start)
    if end is not None:
        conditions.append(case_date < end)
    if filters.company_id is not None:
        conditions.append(Case.company_id == filters.company_id)
    if filters.channel is not None:
        conditions.append(Chat.channel == Channel(filters.channel))
    if filters.department_id is not None:
        conditions.append(
            func.coalesce(Case.department_id, Employee.department_id) == filters.department_id
        )
    if filters.category_id is not None:
        conditions.append(Case.category_id == filters.category_id)
    if filters.employee_id is not None:
        conditions.append(Case.assignee_employee_id == filters.employee_id)
    return conditions


def _load_cases(
    db: Session,
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
    *,
    recognized_only: bool,
) -> list[Case]:
    stmt = (
        select(Case)
        .outerjoin(Chat, Case.chat_id == Chat.id)
        .outerjoin(Employee, Case.assignee_employee_id == Employee.id)
        .where(*_case_conditions(filters, start, end))
    )
    if recognized_only:
        stmt = stmt.where(
            or_(Case.message_class.is_(None), Case.message_class != MessageClass.informational),
            or_(
                Case.recommended_action.is_(None),
                Case.recommended_action != RecommendedAction.no_action,
            ),
        )
    stmt = stmt.order_by(Case.created_at, Case.id)
    return list(db.scalars(stmt).all())


def _share(part: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(part / total, 4)


def _manual_review_conditions(
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
) -> list[Any]:
    conditions: list[Any] = []
    if start is not None:
        conditions.append(ManualReviewItem.created_at >= start)
    if end is not None:
        conditions.append(ManualReviewItem.created_at < end)
    if filters.company_id is not None:
        conditions.append(Case.company_id == filters.company_id)
    if filters.channel is not None:
        conditions.append(Chat.channel == Channel(filters.channel))
    if filters.department_id is not None:
        conditions.append(
            func.coalesce(Case.department_id, Employee.department_id) == filters.department_id
        )
    if filters.category_id is not None:
        conditions.append(Case.category_id == filters.category_id)
    if filters.employee_id is not None:
        conditions.append(
            or_(
                Case.assignee_employee_id == filters.employee_id,
                ManualReviewItem.assigned_to == filters.employee_id,
                ManualReviewItem.resolved_by == filters.employee_id,
            )
        )
    return conditions


def _load_resolved_reviews(
    db: Session,
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
) -> list[ManualReviewItem]:
    stmt = (
        select(ManualReviewItem)
        .outerjoin(Case, ManualReviewItem.case_id == Case.id)
        .outerjoin(Chat, Case.chat_id == Chat.id)
        .outerjoin(Employee, Case.assignee_employee_id == Employee.id)
        .where(
            ManualReviewItem.status == ManualReviewStatus.resolved,
            *_manual_review_conditions(filters, start, end),
        )
    )
    return list(db.scalars(stmt).all())


def _accuracy_proxies(
    reviews: list[ManualReviewItem],
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved = len(reviews)
    corrected = 0
    routing_corrected = 0
    for item in reviews:
        resolution = item.resolution if isinstance(item.resolution, dict) else {}
        if resolution.get("decision") == "correct":
            corrected += 1
        changes = resolution.get("changes")
        changed_keys = set(changes.keys()) if isinstance(changes, dict) else set()
        if changed_keys & ROUTING_CHANGE_KEYS or resolution.get("primary_employee_override"):
            routing_corrected += 1
    classification_value = round(1 - corrected / resolved, 4) if resolved > 0 else None
    routing_value = round(1 - routing_corrected / resolved, 4) if resolved > 0 else None
    classification = {
        "resolved": resolved,
        "corrected": corrected,
        "value": classification_value,
        "note": (
            "Прокси: 1 - доля решённых manual review с решением correct. "
            "Точность классификатора на контрольной выборке считается скриптом "
            "evaluate_classifier."
        ),
    }
    routing = {
        "resolved": resolved,
        "corrected": routing_corrected,
        "value": routing_value,
        "note": (
            "Прокси: 1 - доля решённых manual review, где трекер менял маршрут "
            "(категорию/подкатегорию/класс/действие) или переопределял исполнителя."
        ),
    }
    return classification, routing


def _inbound_messages_metric(
    db: Session,
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
) -> dict[str, Any]:
    stmt = (
        select(InboundMessage.channel, func.count())
        .select_from(InboundMessage)
        .outerjoin(
            Chat,
            and_(
                Chat.channel == InboundMessage.channel,
                Chat.external_chat_id == InboundMessage.external_chat_id,
            ),
        )
        .outerjoin(Case, InboundMessage.case_id == Case.id)
        .outerjoin(Employee, Case.assignee_employee_id == Employee.id)
        .where(InboundMessage.direction == MessageDirection.inbound)
    )
    if start is not None:
        stmt = stmt.where(InboundMessage.created_at >= start)
    if end is not None:
        stmt = stmt.where(InboundMessage.created_at < end)
    if filters.channel is not None:
        stmt = stmt.where(InboundMessage.channel == Channel(filters.channel))
    if filters.company_id is not None:
        stmt = stmt.where(
            or_(
                Chat.company_id == filters.company_id,
                Case.company_id == filters.company_id,
            )
        )
    if filters.department_id is not None:
        stmt = stmt.where(
            func.coalesce(Case.department_id, Employee.department_id) == filters.department_id
        )
    if filters.category_id is not None:
        stmt = stmt.where(Case.category_id == filters.category_id)
    if filters.employee_id is not None:
        stmt = stmt.where(Case.assignee_employee_id == filters.employee_id)
    stmt = stmt.group_by(InboundMessage.channel)
    counts = {channel.value: 0 for channel in Channel}
    for channel, count in db.execute(stmt).all():
        key = channel.value if isinstance(channel, Channel) else str(channel)
        counts[key] = int(count)
    return {"total": sum(counts.values()), "by_channel": counts}


def _duplicates_prevented_metric(
    db: Session,
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
) -> dict[str, Any]:
    stmt = (
        select(AuditLog.action, func.count())
        .where(AuditLog.action.in_(DUPLICATE_PREVENTED_ACTIONS))
        .group_by(AuditLog.action)
    )
    if start is not None:
        stmt = stmt.where(AuditLog.created_at >= start)
    if end is not None:
        stmt = stmt.where(AuditLog.created_at < end)
    if filters.company_id is not None:
        stmt = stmt.where(AuditLog.details["company_id"].astext == str(filters.company_id))
    by_action = dict.fromkeys(DUPLICATE_PREVENTED_ACTIONS, 0)
    for action, count in db.execute(stmt).all():
        by_action[str(action)] = int(count)
    return {"total": sum(by_action.values()), "by_action": by_action}


def _duplicates_created_metric(
    all_filtered_cases: list[Case],
) -> dict[str, Any]:
    try:
        client = get_bitrix_client()
        tasks: list[dict[str, Any]] = []
        offset = 0
        while offset < 5000:
            batch = client.list_tasks({}, limit=100, offset=offset)
            if not isinstance(batch, list) or not batch:
                break
            tasks.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < 100:
                break
            offset += 100
    except Exception as exc:  # noqa: BLE001 — недоступность Bitrix не ломает аналитику
        return {
            "value": None,
            "available": False,
            "duplicate_groups": None,
            "note": f"Bitrix24 недоступен: {exc}",
        }

    allowed_case_ids = {str(case.id) for case in all_filtered_cases}
    groups: dict[str, list[Any]] = defaultdict(list)
    for task in tasks:
        uf_fields = task.get("ufFields") or task.get("uf_fields") or {}
        case_id = task.get("UF_AI_CASE_ID")
        if not case_id and isinstance(uf_fields, dict):
            case_id = uf_fields.get("UF_AI_CASE_ID")
        if case_id:
            key = str(case_id)
            if key in allowed_case_ids:
                groups[key].append(task.get("id"))
    duplicate_groups = {case_id: ids for case_id, ids in groups.items() if len(ids) > 1}
    extras = sum(len(ids) - 1 for ids in duplicate_groups.values())
    return {
        "value": extras,
        "available": True,
        "duplicate_groups": len(duplicate_groups),
        "note": "Количество лишних задач Bitrix24 с одинаковым UF_AI_CASE_ID (норма — 0).",
    }


def _time_to_task_metric(cases: list[Case]) -> dict[str, Any]:
    values: list[float] = []
    for case in cases:
        if case.first_message_at is None or case.transferred_at is None:
            continue
        first = case.first_message_at
        transferred = case.transferred_at
        if first.tzinfo is None:
            first = first.replace(tzinfo=UTC)
        if transferred.tzinfo is None:
            transferred = transferred.replace(tzinfo=UTC)
        seconds = max(0.0, (transferred - first).total_seconds())
        values.append(seconds)
    if not values:
        return {
            "count": 0,
            "avg_seconds": None,
            "median_seconds": None,
            "p90_seconds": None,
            "unit": "seconds",
        }
    ordered = sorted(values)
    p90_index = max(0, math.ceil(0.9 * len(ordered)) - 1)
    return {
        "count": len(values),
        "avg_seconds": round(statistics.mean(values), 2),
        "median_seconds": round(statistics.median(values), 2),
        "p90_seconds": round(ordered[p90_index], 2),
        "unit": "seconds",
    }


def _outbox_matches_case_filters(
    outbox: OutboxMessage,
    *,
    case_ids: set[uuid.UUID],
    outbound_ids: set[uuid.UUID],
    inbound_ids: set[uuid.UUID],
    raw_event_ids: set[uuid.UUID],
    chat_ids: set[uuid.UUID],
) -> bool:
    payload = outbox.payload or {}

    def _uuid(value: Any) -> uuid.UUID | None:
        return _parse_uuid(value)

    if outbox.topic == "case.dispatch":
        aggregate_id = _uuid(outbox.aggregate_id)
        candidate = _uuid(payload.get("case_id")) or aggregate_id
        return candidate in case_ids
    if outbox.topic == "outbound.send":
        return _uuid(payload.get("outbound_message_id")) in outbound_ids
    if outbox.topic == "inbound_message.classify":
        return _uuid(payload.get("inbound_message_id")) in inbound_ids
    if outbox.topic == "raw_event.process":
        return _uuid(payload.get("raw_event_id")) in raw_event_ids
    if outbox.topic == "chat.group.flush":
        candidate = _uuid(payload.get("chat_id")) or _uuid(outbox.aggregate_id)
        return candidate in chat_ids
    return False


def _integration_errors_metric(
    db: Session,
    filters: AnalyticsFilters,
    start: datetime | None,
    end: datetime | None,
    all_filtered_cases: list[Case],
) -> dict[str, Any]:
    outbox_stmt = select(OutboxMessage).where(OutboxMessage.status == OutboxStatus.dead)
    if start is not None:
        outbox_stmt = outbox_stmt.where(OutboxMessage.created_at >= start)
    if end is not None:
        outbox_stmt = outbox_stmt.where(OutboxMessage.created_at < end)
    dead_items = list(db.scalars(outbox_stmt.order_by(OutboxMessage.created_at)).all())

    if filters.has_case_filters():
        case_ids = {case.id for case in all_filtered_cases}
        outbound_ids = (
            set(
                db.scalars(
                    select(OutboundMessage.id).where(OutboundMessage.case_id.in_(case_ids))
                ).all()
            )
            if case_ids
            else set()
        )
        inbound_ids = (
            set(
                db.scalars(
                    select(InboundMessage.id).where(InboundMessage.case_id.in_(case_ids))
                ).all()
            )
            if case_ids
            else set()
        )
        raw_event_ids = (
            set(
                db.scalars(
                    select(InboundMessage.raw_event_id).where(InboundMessage.case_id.in_(case_ids))
                ).all()
            )
            if case_ids
            else set()
        )
        chat_ids = {case.chat_id for case in all_filtered_cases if case.chat_id is not None}
        dead_items = [
            item
            for item in dead_items
            if _outbox_matches_case_filters(
                item,
                case_ids=case_ids,
                outbound_ids=outbound_ids,
                inbound_ids=inbound_ids,
                raw_event_ids=raw_event_ids,
                chat_ids=chat_ids,
            )
        ]

    reason_counter: Counter[tuple[str, str]] = Counter()
    for item in dead_items:
        error = (item.last_error or "unknown").strip()
        reason_counter[(item.topic, error)] += 1
    top_reasons = [
        {"topic": topic, "error": error, "count": count}
        for (topic, error), count in reason_counter.most_common(5)
    ]

    review_stmt = (
        select(func.count())
        .select_from(ManualReviewItem)
        .outerjoin(Case, ManualReviewItem.case_id == Case.id)
        .outerjoin(Chat, Case.chat_id == Chat.id)
        .outerjoin(Employee, Case.assignee_employee_id == Employee.id)
        .where(
            ManualReviewItem.reason == ManualReviewReason.integration_error,
            ManualReviewItem.status == ManualReviewStatus.open,
            *_manual_review_conditions(filters, start, end),
        )
    )
    open_reviews = int(db.scalar(review_stmt) or 0)
    return {
        "outbox_dead": len(dead_items),
        "top_reasons": top_reasons,
        "open_integration_reviews": open_reviews,
    }


def _workload_metric(db: Session, cases: list[Case]) -> dict[str, Any]:
    companies = {company.id: company for company in db.scalars(select(Company)).all()}
    departments = {department.id: department for department in db.scalars(select(Department)).all()}
    employees = {employee.id: employee for employee in db.scalars(select(Employee)).all()}

    company_counts: Counter[uuid.UUID] = Counter()
    department_counts: Counter[uuid.UUID | None] = Counter()
    employee_counts: Counter[uuid.UUID | None] = Counter()

    for case in cases:
        company_counts[case.company_id] += 1
        assignee = employees.get(case.assignee_employee_id) if case.assignee_employee_id else None
        department_id = case.department_id or (assignee.department_id if assignee else None)
        department_counts[department_id] += 1
        employee_counts[case.assignee_employee_id] += 1

    by_company = sorted(
        (
            {
                "company_id": str(company_id),
                "name": companies[company_id].name if company_id in companies else "—",
                "count": count,
            }
            for company_id, count in company_counts.items()
        ),
        key=lambda item: (-item["count"], item["name"]),
    )
    by_department = sorted(
        (
            {
                "department_id": str(department_id) if department_id else None,
                "name": (
                    departments[department_id].name
                    if department_id in departments
                    else "Без отдела"
                ),
                "count": count,
            }
            for department_id, count in department_counts.items()
        ),
        key=lambda item: (-item["count"], item["name"]),
    )
    by_employee = sorted(
        (
            {
                "employee_id": str(employee_id) if employee_id else None,
                "name": (
                    employees[employee_id].full_name if employee_id in employees else "Не назначен"
                ),
                "count": count,
            }
            for employee_id, count in employee_counts.items()
        ),
        key=lambda item: (-item["count"], item["name"]),
    )
    return {
        "by_company": by_company,
        "by_department": by_department,
        "by_employee": by_employee,
    }


def compute_metrics(
    db: Session,
    filters: AnalyticsFilters | None = None,
) -> dict[str, Any]:
    """Собрать все метрики аналитики по фильтрам (по умолчанию — 30 дней)."""
    filters = filters or AnalyticsFilters()
    start, end, default_applied = filters.resolved_period()

    inbound = _inbound_messages_metric(db, filters, start, end)
    recognized_cases = _load_cases(db, filters, start, end, recognized_only=True)
    all_filtered_cases = _load_cases(db, filters, start, end, recognized_only=False)
    recognized = len(recognized_cases)
    case_ids = [case.id for case in recognized_cases]

    manual_case_ids: set[uuid.UUID] = set()
    if case_ids:
        manual_case_ids = {
            case_id
            for case_id in db.scalars(
                select(ManualReviewItem.case_id).where(ManualReviewItem.case_id.in_(case_ids))
            ).all()
            if case_id is not None
        }
    auto_count = sum(
        1
        for case in recognized_cases
        if case.status in AUTO_PROCESSED_STATUSES and case.id not in manual_case_ids
    )
    tracker_count = sum(1 for case in recognized_cases if case.id in manual_case_ids)

    resolved_reviews = _load_resolved_reviews(db, filters, start, end)
    classification_proxy, routing_proxy = _accuracy_proxies(resolved_reviews)
    duplicates_prevented = _duplicates_prevented_metric(db, filters, start, end)
    duplicates_created = _duplicates_created_metric(all_filtered_cases)
    time_to_task = _time_to_task_metric(recognized_cases)
    integration_errors = _integration_errors_metric(db, filters, start, end, all_filtered_cases)
    workload = _workload_metric(db, recognized_cases)

    period = filters.resolved_period()
    date_from = filters.date_from
    date_to = filters.date_to
    if date_from is None and date_to is None:
        today = datetime.now(UTC).date()
        date_to = today
        date_from = today - timedelta(days=29)

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "filters": filters.to_dict(),
        "period": {
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "default_applied": default_applied,
            "is_default_range": period[2],
        },
        "inbound_messages": inbound,
        "recognized_cases": recognized,
        "auto_processed": {
            "count": auto_count,
            "share": _share(auto_count, recognized),
            "total": recognized,
        },
        "transferred_to_tracker": {
            "count": tracker_count,
            "share": _share(tracker_count, recognized),
            "total": recognized,
        },
        "classification_accuracy_proxy": classification_proxy,
        "routing_accuracy_proxy": routing_proxy,
        "duplicates_prevented": duplicates_prevented,
        "duplicates_created": duplicates_created,
        "time_to_task": time_to_task,
        "integration_errors": integration_errors,
        "workload": workload,
    }


build_metrics = compute_metrics


def _format_share(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _metric_rows(metrics: dict[str, Any]) -> list[list[Any]]:
    period = metrics.get("period") or {}
    inbound = metrics.get("inbound_messages") or {}
    auto = metrics.get("auto_processed") or {}
    tracker = metrics.get("transferred_to_tracker") or {}
    classification = metrics.get("classification_accuracy_proxy") or {}
    routing = metrics.get("routing_accuracy_proxy") or {}
    duplicates_prevented = metrics.get("duplicates_prevented") or {}
    duplicates_created = metrics.get("duplicates_created") or {}
    time_to_task = metrics.get("time_to_task") or {}
    integration = metrics.get("integration_errors") or {}
    rows: list[list[Any]] = [
        ["period", "Период", f"{period.get('date_from')} — {period.get('date_to')}", ""],
        ["inbound_messages", "Входящие сообщения", inbound.get("total", 0), ""],
        [
            "inbound_messages.telegram",
            "Входящие: Telegram",
            (inbound.get("by_channel") or {}).get("telegram", 0),
            "",
        ],
        [
            "inbound_messages.max",
            "Входящие: MAX",
            (inbound.get("by_channel") or {}).get("max", 0),
            "",
        ],
        ["recognized_cases", "Распознанные обращения", metrics.get("recognized_cases", 0), ""],
        [
            "auto_processed",
            "Авто-обработано без ручной проверки",
            auto.get("count", 0),
            _format_share(auto.get("share")),
        ],
        [
            "transferred_to_tracker",
            "Передано в ручную проверку",
            tracker.get("count", 0),
            _format_share(tracker.get("share")),
        ],
        [
            "classification_accuracy_proxy",
            "Точность классификации (прокси)",
            classification.get("value"),
            classification.get("note", ""),
        ],
        [
            "routing_accuracy_proxy",
            "Точность маршрутизации (прокси)",
            routing.get("value"),
            routing.get("note", ""),
        ],
        [
            "duplicates_prevented",
            "Предотвращено дублей",
            duplicates_prevented.get("total", 0),
            "",
        ],
        [
            "duplicates_created",
            "Создано дублей задач",
            duplicates_created.get("value"),
            duplicates_created.get("note", ""),
        ],
        [
            "time_to_task.avg_seconds",
            "Время до постановки задачи, среднее (сек)",
            time_to_task.get("avg_seconds"),
            f"count={time_to_task.get('count', 0)}",
        ],
        [
            "time_to_task.median_seconds",
            "Время до постановки задачи, медиана (сек)",
            time_to_task.get("median_seconds"),
            "",
        ],
        [
            "time_to_task.p90_seconds",
            "Время до постановки задачи, p90 (сек)",
            time_to_task.get("p90_seconds"),
            "",
        ],
        [
            "integration_errors.outbox_dead",
            "Ошибки интеграций: outbox dead",
            integration.get("outbox_dead", 0),
            "",
        ],
        [
            "integration_errors.open_reviews",
            "Ошибки интеграций: открытые integration_error",
            integration.get("open_integration_reviews", 0),
            "",
        ],
    ]
    for action, count in (duplicates_prevented.get("by_action") or {}).items():
        rows.append([f"duplicates_prevented.{action}", f"Предотвращено: {action}", count, ""])
    return rows


def export_csv(metrics: dict[str, Any], filters: AnalyticsFilters | None = None) -> bytes:
    """Выгрузить метрики в CSV (UTF-8 BOM, разделитель «;», русские заголовки)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerow(["Код", "Показатель", "Значение", "Примечание"])
    for code, label, value, note in _metric_rows(metrics):
        writer.writerow([code, label, "" if value is None else value, note or ""])

    workload = metrics.get("workload") or {}
    writer.writerow([])
    writer.writerow(["Нагрузка", "", "", ""])
    writer.writerow(["Тип", "ID", "Название", "Количество"])
    for item in workload.get("by_company") or []:
        writer.writerow(["Компания", item.get("company_id"), item.get("name"), item.get("count")])
    for item in workload.get("by_department") or []:
        writer.writerow(
            ["Отдел", item.get("department_id") or "", item.get("name"), item.get("count")]
        )
    for item in workload.get("by_employee") or []:
        writer.writerow(
            ["Сотрудник", item.get("employee_id") or "", item.get("name"), item.get("count")]
        )

    integration = metrics.get("integration_errors") or {}
    writer.writerow([])
    writer.writerow(["Ошибки", "", "", ""])
    writer.writerow(["Топик", "Ошибка", "Количество", ""])
    for item in integration.get("top_reasons") or []:
        writer.writerow([item.get("topic"), item.get("error"), item.get("count"), ""])

    if filters is not None:
        filter_data = filters.to_dict()
        writer.writerow([])
        writer.writerow(["Фильтры", "", "", ""])
        for key, value in filter_data.items():
            writer.writerow([key, "", "" if value is None else value, ""])

    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def export_xlsx(metrics: dict[str, Any], filters: AnalyticsFilters | None = None) -> bytes:
    """Выгрузить метрики в XLSX: листы «Сводка», «Нагрузка», «Ошибки»."""
    workbook = Workbook()

    summary = workbook.active
    summary.title = "Сводка"
    summary.append(["Код", "Показатель", "Значение", "Примечание"])
    for code, label, value, note in _metric_rows(metrics):
        summary.append([code, label, value, note or ""])
    if filters is not None:
        summary.append([])
        summary.append(["Фильтры", "", "", ""])
        for key, value in filters.to_dict().items():
            summary.append([key, "", value, ""])

    workload_sheet = workbook.create_sheet("Нагрузка")
    workload_sheet.append(["Тип", "ID", "Название", "Количество"])
    workload = metrics.get("workload") or {}
    for item in workload.get("by_company") or []:
        workload_sheet.append(
            ["Компания", item.get("company_id"), item.get("name"), item.get("count")]
        )
    for item in workload.get("by_department") or []:
        workload_sheet.append(
            ["Отдел", item.get("department_id") or "", item.get("name"), item.get("count")]
        )
    for item in workload.get("by_employee") or []:
        workload_sheet.append(
            ["Сотрудник", item.get("employee_id") or "", item.get("name"), item.get("count")]
        )

    errors_sheet = workbook.create_sheet("Ошибки")
    integration = metrics.get("integration_errors") or {}
    errors_sheet.append(["Ошибки интеграций: outbox dead", integration.get("outbox_dead", 0)])
    errors_sheet.append(
        [
            "Ошибки интеграций: открытые integration_error",
            integration.get("open_integration_reviews", 0),
        ]
    )
    errors_sheet.append([])
    errors_sheet.append(["Топик", "Ошибка", "Количество"])
    for item in integration.get("top_reasons") or []:
        errors_sheet.append([item.get("topic"), item.get("error"), item.get("count")])

    bold = Font(bold=True)
    for sheet in workbook.worksheets:
        for cell in sheet[1]:
            cell.font = bold
        sheet.freeze_panes = "A2"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
