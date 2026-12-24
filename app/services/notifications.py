"""Внутренние уведомления сотрудникам: идемпотентное создание и аудит."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Notification
from app.services.audit import record_audit


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _kind_value(kind: Any) -> str:
    return str(getattr(kind, "value", kind))


def get_or_create_notification(
    db: Session,
    *,
    case_id: uuid.UUID | None,
    employee_id: uuid.UUID | None,
    kind: Any,
    payload: dict[str, Any] | None = None,
) -> tuple[Notification, bool]:
    """Идемпотентно создать уведомление по ``(case_id, kind)``.

    Возвращает ``(notification, created)``. При повторе возвращается существующая
    запись, новая не создаётся; в аудит пишется ``notification_duplicate``.
    """
    kind_value = _kind_value(kind)
    stmt = select(Notification).where(Notification.kind == kind_value)
    if case_id is None:
        stmt = stmt.where(Notification.case_id.is_(None))
    else:
        stmt = stmt.where(Notification.case_id == case_id)
    existing = db.scalar(stmt.order_by(Notification.created_at, Notification.id).limit(1))
    if existing is not None:
        record_audit(
            db,
            "notification_duplicate",
            entity_type="notification",
            entity_id=str(existing.id),
            details={
                "case_id": str(case_id) if case_id else None,
                "employee_id": str(employee_id) if employee_id else None,
                "kind": kind_value,
            },
        )
        return existing, False

    now = _utcnow()
    notification = Notification(
        case_id=case_id,
        employee_id=employee_id,
        kind=kind_value,
        payload=dict(payload or {}),
        status="sent",
        sent_at=now,
    )
    db.add(notification)
    db.flush()
    record_audit(
        db,
        "notification_created",
        entity_type="notification",
        entity_id=str(notification.id),
        details={
            "case_id": str(case_id) if case_id else None,
            "employee_id": str(employee_id) if employee_id else None,
            "kind": kind_value,
            "payload": dict(payload or {}),
        },
    )
    return notification, True


def create_notification(
    db: Session,
    *,
    case_id: uuid.UUID | None,
    employee_id: uuid.UUID | None,
    kind: Any,
    payload: dict[str, Any] | None = None,
) -> Notification:
    """Создать уведомление, если такого ещё нет (без commit)."""
    notification, _created = get_or_create_notification(
        db,
        case_id=case_id,
        employee_id=employee_id,
        kind=kind,
        payload=payload,
    )
    return notification
