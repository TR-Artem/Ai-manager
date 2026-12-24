"""Enum-типы предметной области и хелпер для нативных Postgres-enum.

Все enum-значения хранятся в БД как нативные PostgreSQL ENUM-типы. Хелпер
:func:`sa_enum` гарантирует, что в БД попадают строковые ``.value`` перечислений
(например, ``"telegram"``), а не имена членов Python-enum.
"""

from __future__ import annotations

from enum import Enum, StrEnum
from typing import Any

from sqlalchemy import Enum as SAEnum


class Channel(StrEnum):
    telegram = "telegram"
    max = "max"


class MessageClass(StrEnum):
    task = "task"
    consultation = "consultation"
    clarification = "clarification"
    addition = "addition"
    claim = "claim"
    informational = "informational"
    ambiguous = "ambiguous"


class RecommendedAction(StrEnum):
    create_task = "create_task"
    append_to_case = "append_to_case"
    clarify_client = "clarify_client"
    escalate_human = "escalate_human"
    no_action = "no_action"


class CaseStatus(StrEnum):
    new = "new"
    awaiting_clarification = "awaiting_clarification"
    classified = "classified"
    transferred_to_crm = "transferred_to_crm"
    in_progress = "in_progress"
    done = "done"
    closed = "closed"
    error_manual_review = "error_manual_review"


class Urgency(StrEnum):
    low = "low"
    normal = "normal"
    high = "high"
    critical = "critical"


class AutomationMode(StrEnum):
    test = "test"
    manual = "manual"
    auto = "auto"


class EventStatus(StrEnum):
    received = "received"
    queued = "queued"
    processing = "processing"
    processed = "processed"
    duplicate = "duplicate"
    failed = "failed"
    manual_review = "manual_review"


class OutboxStatus(StrEnum):
    pending = "pending"
    processing = "processing"
    sent = "sent"
    failed = "failed"
    dead = "dead"


class ManualReviewStatus(StrEnum):
    open = "open"
    resolved = "resolved"
    cancelled = "cancelled"


class ManualReviewReason(StrEnum):
    low_confidence = "low_confidence"
    invalid_ai_output = "invalid_ai_output"
    chat_not_found = "chat_not_found"
    company_inactive = "company_inactive"
    ambiguous_company = "ambiguous_company"
    no_assignee = "no_assignee"
    unclear_link = "unclear_link"
    claim_high_risk = "claim_high_risk"
    integration_error = "integration_error"
    other = "other"


class MessageDirection(StrEnum):
    inbound = "inbound"
    outbound = "outbound"
    system = "system"


class NotificationKind(StrEnum):
    assignee_notified = "assignee_notified"
    reminder_not_started = "reminder_not_started"
    sla_approaching = "sla_approaching"
    sla_violated = "sla_violated"
    manager_escalation = "manager_escalation"
    result_validation_failed = "result_validation_failed"
    result_awaits_sending = "result_awaits_sending"
    quality_control = "quality_control"
    repeat_question = "repeat_question"
    other = "other"


def sa_enum(enum_cls: type[Enum], name: str, **kwargs: Any) -> SAEnum:
    """Создать нативный Postgres-enum из Python-enum.

    ``values_callable`` отдаёт список строковых значений перечисления, поэтому в
    БД хранятся ``.value`` (а не ``.name``), а SQLAlchemy корректно
    конвертирует Python-члены enum в строки и обратно.
    """
    return SAEnum(
        enum_cls,
        name=name,
        values_callable=lambda e: [m.value for m in e],
        native_enum=True,
        **kwargs,
    )
