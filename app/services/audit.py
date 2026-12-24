"""Вспомогательные функции записи в журнал аудита."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog


def record_audit(
    db: Session,
    action: str,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    details: dict[str, Any] | None = None,
    actor_type: str = "system",
    actor_id: str | None = None,
    ip_address: str | None = None,
) -> AuditLog:
    """Добавить запись в ``audit_log`` без коммита (коммитит вызывающий код)."""
    entry = AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details or {},
        ip_address=ip_address,
    )
    db.add(entry)
    return entry
