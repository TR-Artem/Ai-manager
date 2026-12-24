"""Общие хелперы очереди ручной проверки."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ManualReviewItem
from app.models.enums import ManualReviewReason, ManualReviewStatus


def ensure_case_manual_review(
    db: Session,
    *,
    case_id: uuid.UUID,
    reason: ManualReviewReason,
    proposed_payload: dict[str, Any] | None = None,
    raw_event_id: uuid.UUID | None = None,
    assigned_to: uuid.UUID | None = None,
) -> ManualReviewItem:
    """Идемпотентно создать элемент ручной проверки для кейса (case_id + reason)."""
    existing = db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.case_id == case_id,
            ManualReviewItem.reason == reason,
        )
    )
    if existing is not None:
        return existing
    item = ManualReviewItem(
        case_id=case_id,
        raw_event_id=raw_event_id,
        reason=reason,
        status=ManualReviewStatus.open,
        proposed_payload=proposed_payload or {},
        assigned_to=assigned_to,
    )
    db.add(item)
    db.flush()
    return item
