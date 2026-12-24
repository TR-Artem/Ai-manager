"""Группировка входящих сообщений чата в окне и отложенный flush пакета."""

from __future__ import annotations

import logging
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    Case,
    Chat,
    Company,
    InboundMessage,
    OutboundMessage,
    OutboxMessage,
    SystemSetting,
)
from app.models.enums import CaseStatus, MessageDirection, OutboxStatus
from app.services.outbox import enqueue_outbox

logger = logging.getLogger("app.grouping")

MAX_BATCH_MESSAGES = 20
PENDING_SHORT_ANSWER_MAX_LEN = 200


def _valid_window(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def get_grouping_window_seconds(db: Session, company: Company | None) -> float:
    """Окно группировки: company.settings → system_settings → config (default 45)."""
    if company is not None and isinstance(company.settings, dict):
        company_value = _valid_window(company.settings.get("grouping_window_seconds"))
        if company_value is not None:
            return company_value
    setting = db.get(SystemSetting, "grouping_window_seconds")
    if setting is not None:
        system_value = _valid_window(setting.value)
        if system_value is not None:
            return system_value
    return float(settings.GROUPING_WINDOW_SECONDS)


def _find_pending_flush(db: Session, chat_id: uuid.UUID) -> OutboxMessage | None:
    pending = db.scalars(
        select(OutboxMessage)
        .where(
            OutboxMessage.topic == "chat.group.flush",
            OutboxMessage.status == OutboxStatus.pending,
        )
        .order_by(OutboxMessage.created_at, OutboxMessage.id)
    ).all()
    for item in pending:
        payload = item.payload or {}
        if str(payload.get("chat_id")) == str(chat_id):
            return item
    return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _quote_candidates(quote: dict[str, Any] | None) -> set[str]:
    if not isinstance(quote, dict):
        return set()
    candidates: set[str] = set()
    for key in ("message_id", "id", "external_message_id", "messageId", "externalMessageId"):
        value = quote.get(key)
        if isinstance(value, str) and value:
            candidates.add(value)
    return candidates


def _looks_like_short_answer(text: str | None) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if len(stripped) <= PENDING_SHORT_ANSWER_MAX_LEN:
        return True
    low = stripped.lower().replace("ё", "е")
    if re.search(r"\d", stripped):
        return True
    if any(marker in low for marker in ("сумма", "готово", "отправьте")):
        return True
    return bool(re.search(r"(?<![а-яa-z])да(?![а-яa-z])", low))


def _is_awaiting_reply(db: Session, chat: Chat, message: InboundMessage) -> bool:
    awaiting_cases = db.scalars(
        select(Case).where(
            Case.chat_id == chat.id,
            Case.status == CaseStatus.awaiting_clarification,
        )
    ).all()
    if not awaiting_cases:
        return False
    quote_ids = _quote_candidates(message.quote)
    if quote_ids:
        matched = db.scalar(
            select(OutboundMessage)
            .where(
                OutboundMessage.case_id.in_([case.id for case in awaiting_cases]),
                OutboundMessage.external_message_id.in_(quote_ids),
            )
            .limit(1)
        )
        if matched is not None:
            return True
    return len(awaiting_cases) == 1 and _looks_like_short_answer(message.text)


def _schedule_immediate(
    db: Session,
    *,
    chat: Chat,
    company: Company,
    message: InboundMessage,
    now: datetime,
) -> OutboxMessage:
    existing = _find_pending_flush(db, chat.id)
    if existing is not None:
        existing.next_attempt_at = now
        db.flush()
        return existing
    return enqueue_outbox(
        db,
        topic="chat.group.flush",
        aggregate_type="chat",
        aggregate_id=chat.id,
        idempotency_key=f"chat:{chat.id}:group:{message.id}",
        payload={
            "chat_id": str(chat.id),
            "company_id": str(company.id),
            "group_started_at": now.isoformat(),
        },
        next_attempt_at=now,
    )


def schedule_chat_group_flush(
    db: Session,
    chat: Chat,
    company: Company,
    message: InboundMessage,
) -> OutboxMessage:
    """Запланировать/сдвинуть flush группы сообщений чата (без commit)."""
    now = datetime.now(UTC)
    if _is_awaiting_reply(db, chat, message):
        logger.info(
            "Сообщение %s — ответ на уточнение в чате %s, flush немедленно", message.id, chat.id
        )
        return _schedule_immediate(db, chat=chat, company=company, message=message, now=now)

    window = get_grouping_window_seconds(db, company)
    if window <= 0:
        return _schedule_immediate(db, chat=chat, company=company, message=message, now=now)

    existing = _find_pending_flush(db, chat.id)
    if existing is not None:
        payload = existing.payload or {}
        group_started_at = (
            _parse_iso_datetime(payload.get("group_started_at")) or existing.created_at
        )
        if group_started_at is not None and group_started_at.tzinfo is None:
            group_started_at = group_started_at.replace(tzinfo=UTC)
        candidate = now + timedelta(seconds=window)
        if group_started_at is not None:
            max_wait_deadline = group_started_at + timedelta(seconds=2 * window)
            candidate = min(candidate, max_wait_deadline)
        existing.next_attempt_at = candidate
        db.flush()
        logger.info(
            "Окно flush чата %s сдвинуто на %s (window=%s сек)",
            chat.id,
            candidate.isoformat(),
            window,
        )
        return existing

    next_attempt_at = now + timedelta(seconds=window)
    item = enqueue_outbox(
        db,
        topic="chat.group.flush",
        aggregate_type="chat",
        aggregate_id=chat.id,
        idempotency_key=f"chat:{chat.id}:group:{message.id}",
        payload={
            "chat_id": str(chat.id),
            "company_id": str(company.id),
            "group_started_at": now.isoformat(),
        },
        next_attempt_at=next_attempt_at,
    )
    logger.info(
        "Запланирован flush чата %s через %s сек (сообщение %s)",
        chat.id,
        window,
        message.id,
    )
    return item


def flush_chat_group(db: Session, chat_id: uuid.UUID | str) -> None:
    """Обработать накопленные pending-сообщения чата пакетом (без commit)."""
    try:
        chat_uuid = chat_id if isinstance(chat_id, uuid.UUID) else uuid.UUID(str(chat_id))
    except (ValueError, TypeError):
        logger.warning("Некорректный chat_id для flush: %r", chat_id)
        return
    chat = db.get(Chat, chat_uuid)
    if chat is None:
        logger.warning("Чат %s не найден для flush", chat_uuid)
        return
    company = db.get(Company, chat.company_id)
    if company is None:
        logger.warning("Компания чата %s не найдена", chat.id)
        return

    messages = list(
        db.scalars(
            select(InboundMessage)
            .where(
                InboundMessage.channel == chat.channel,
                InboundMessage.external_chat_id == chat.external_chat_id,
                InboundMessage.direction == MessageDirection.inbound,
                InboundMessage.message_type != "system",
                InboundMessage.processing_status == "pending",
                InboundMessage.case_id.is_(None),
            )
            .order_by(
                func.coalesce(InboundMessage.sent_at, InboundMessage.created_at),
                InboundMessage.created_at,
                InboundMessage.id,
            )
            .limit(MAX_BATCH_MESSAGES)
        ).all()
    )
    if not messages:
        logger.info("Чат %s: нет pending-сообщений для flush", chat.id)
        return

    for message in messages:
        message.processing_status = "buffered"
    db.flush()

    from app.services.classifier.service import classify_bundle

    classify_bundle(db, messages, chat, company)
    logger.info("Чат %s: обработан пакет из %s сообщений", chat.id, len(messages))
