"""Исходящие сообщения клиентам: шаблоны, outbox и отправка через Mock Wazzup."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.labels import label_required_data_list
from app.models import Case, MessageTemplate, OutboundMessage
from app.models.enums import Channel
from app.services import wazzup_client
from app.services.audit import record_audit
from app.services.outbox import enqueue_outbox

logger = logging.getLogger("app.outbound")


class OutboundTemplateError(Exception):
    """Шаблон не найден или неактивен."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Шаблон {code!r} не найден или неактивен")
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(UTC)


def render_template(db: Session, code: str, values: dict[str, Any] | None = None) -> str:
    """Взять активный шаблон по коду и подставить ``{{ key }}``."""
    template = db.scalar(
        select(MessageTemplate).where(
            MessageTemplate.code == code,
            MessageTemplate.is_active.is_(True),
        )
    )
    if template is None:
        raise OutboundTemplateError(code)
    text = template.body
    for key, value in (values or {}).items():
        text = text.replace("{{ " + key + " }}", str(value))
        text = text.replace("{{" + key + "}}", str(value))
    return text


def format_missing_data(codes: list[str] | tuple[str, ...] | None) -> str:
    labels = label_required_data_list(codes or [])
    return ", ".join(labels)


def get_or_create_outbound(
    db: Session,
    *,
    case: Case | None,
    channel: Channel | str,
    external_chat_id: str,
    message_type: str,
    text: str,
    idempotency_key: str,
) -> OutboundMessage:
    """Идемпотентно создать исходящее сообщение и поставить ``outbound.send``."""
    existing = db.scalar(
        select(OutboundMessage).where(OutboundMessage.idempotency_key == idempotency_key)
    )
    if existing is not None:
        record_audit(
            db,
            "outbound_duplicate_prevented",
            entity_type="outbound_message",
            entity_id=str(existing.id),
            details={
                "outbound_message_id": str(existing.id),
                "case_id": str(existing.case_id) if existing.case_id else None,
                "company_id": str(case.company_id)
                if case is not None and existing.case_id == case.id
                else None,
                "idempotency_key": idempotency_key,
                "source": "idempotency_key",
            },
        )
        return existing
    channel_value = channel if isinstance(channel, Channel) else Channel(str(channel))
    outbound = OutboundMessage(
        case_id=case.id if case is not None else None,
        channel=channel_value,
        external_chat_id=external_chat_id,
        message_type=message_type,
        text=text,
        status="pending",
        idempotency_key=idempotency_key,
    )
    db.add(outbound)
    db.flush()
    enqueue_outbox(
        db,
        topic="outbound.send",
        aggregate_type="outbound_message",
        aggregate_id=outbound.id,
        idempotency_key=f"outbound-send:{outbound.id}",
        payload={"outbound_message_id": str(outbound.id)},
    )
    return outbound


def enqueue_clarification_outbound(
    db: Session,
    *,
    case: Case,
    channel: Channel | str,
    external_chat_id: str,
    idempotency_key: str,
) -> OutboundMessage:
    """Отрендерить ``clarification_generic`` и идемпотентно поставить отправку."""
    text = render_template(
        db,
        "clarification_generic",
        {"missing_data": format_missing_data(list(case.missing_data or []))},
    )
    return get_or_create_outbound(
        db,
        case=case,
        channel=channel,
        external_chat_id=external_chat_id,
        message_type="text",
        text=text,
        idempotency_key=idempotency_key,
    )


def send_outbound_message(db: Session, outbound_message_id: uuid.UUID | str) -> None:
    """Отправить одно исходящее сообщение (без commit — коммитит outbox)."""
    outbound_uuid = (
        outbound_message_id
        if isinstance(outbound_message_id, uuid.UUID)
        else uuid.UUID(str(outbound_message_id))
    )
    outbound = db.get(OutboundMessage, outbound_uuid)
    if outbound is None:
        logger.warning("outbound_message %s не найден", outbound_uuid)
        return
    if outbound.status == "sent":
        logger.info("outbound_message %s уже отправлен, пропускаю", outbound.id)
        record_audit(
            db,
            "outbound_duplicate_prevented",
            entity_type="outbound_message",
            entity_id=str(outbound.id),
            details={
                "outbound_message_id": str(outbound.id),
                "case_id": str(outbound.case_id) if outbound.case_id else None,
                "idempotency_key": outbound.idempotency_key,
                "source": "already_sent",
            },
        )
        return

    result = wazzup_client.send_message(
        outbound.channel,
        outbound.external_chat_id,
        outbound.text,
        outbound.message_type,
        outbound.idempotency_key,
    )
    external_message_id = result.get("message_id") if isinstance(result, dict) else None
    now = _utcnow()
    outbound.status = "sent"
    outbound.external_message_id = str(external_message_id) if external_message_id else None
    outbound.sent_at = now
    outbound.error = None
    case = db.get(Case, outbound.case_id) if outbound.case_id is not None else None
    if case is not None and case.result_action in {"status_reported", "comment_added"}:
        case.result_sent_to_client_at = now
    if isinstance(result, dict) and result.get("status") == "duplicate":
        record_audit(
            db,
            "outbound_duplicate_prevented",
            entity_type="outbound_message",
            entity_id=str(outbound.id),
            details={
                "outbound_message_id": str(outbound.id),
                "case_id": str(outbound.case_id) if outbound.case_id else None,
                "company_id": str(case.company_id) if case is not None else None,
                "idempotency_key": outbound.idempotency_key,
                "source": "wazzup_duplicate",
            },
        )
    record_audit(
        db,
        "outbound_sent",
        entity_type="outbound_message",
        entity_id=str(outbound.id),
        details={
            "case_id": str(outbound.case_id) if outbound.case_id else None,
            "channel": outbound.channel.value,
            "external_chat_id": outbound.external_chat_id,
            "external_message_id": outbound.external_message_id,
            "message_type": outbound.message_type,
            "idempotency_key": outbound.idempotency_key,
            "wazzup_status": result.get("status") if isinstance(result, dict) else None,
        },
    )
    logger.info(
        "Исходящее сообщение %s отправлено (case=%s, channel=%s)",
        outbound.id,
        outbound.case_id,
        outbound.channel.value,
    )
