"""Сборка контекста для LLM-классификатора из БД (одно сообщение и пакет)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    InboundMessage,
    OutboundMessage,
    RoutingRule,
    Subcategory,
)
from app.models.enums import CaseStatus, MessageClass, RecommendedAction
from app.services.routing import find_routing_rule

MAX_RECENT_MESSAGES = 10
MAX_RELATED_CASES = 10
MAX_CASE_MESSAGES = 10


def find_required_data_rule(
    db: Session,
    company_id: uuid.UUID,
    category_id: uuid.UUID,
    subcategory_id: uuid.UUID,
) -> RoutingRule | None:
    """Найти активное правило по приоритету специфичности (включая глобальные)."""
    return find_routing_rule(db, company_id, category_id, subcategory_id)


def _categories_directory(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    categories = db.scalars(
        select(Category)
        .where(Category.is_active.is_(True))
        .order_by(Category.sort_order, Category.code)
    ).all()
    result: list[dict[str, Any]] = []
    for category in categories:
        subcategories = db.scalars(
            select(Subcategory)
            .where(
                Subcategory.category_id == category.id,
                Subcategory.is_active.is_(True),
            )
            .order_by(Subcategory.code)
        ).all()
        sub_items: list[dict[str, Any]] = []
        for subcategory in subcategories:
            rule = find_required_data_rule(db, company_id, category.id, subcategory.id)
            sub_items.append(
                {
                    "code": subcategory.code,
                    "name": subcategory.name,
                    "required_data": list(rule.required_data) if rule is not None else [],
                }
            )
        result.append(
            {
                "code": category.code,
                "name": category.name,
                "subcategories": sub_items,
            }
        )
    return result


def _company_cases(db: Session, company: Company) -> list[dict[str, Any]]:
    category_codes = {category.id: category.code for category in db.scalars(select(Category)).all()}
    cases = db.scalars(
        select(Case)
        .where(Case.company_id == company.id)
        .order_by(Case.created_at.desc())
        .limit(MAX_RELATED_CASES)
    ).all()
    return [
        {
            "id": str(case.id),
            "summary": case.summary,
            "status": case.status.value if case.status else None,
            "category": category_codes.get(case.category_id),
        }
        for case in cases
    ]


def _attachments_dict(attachments: list[Any] | None) -> list[dict[str, Any]]:
    result = []
    for attachment in attachments or []:
        if isinstance(attachment, dict):
            result.append(
                {
                    "name": attachment.get("name"),
                    "type": attachment.get("type"),
                }
            )
        else:
            result.append({"name": str(attachment), "type": None})
    return result


def _current_message_dict(message: InboundMessage) -> dict[str, Any]:
    author = None
    if message.author_name or message.author_external_id:
        author = {"id": message.author_external_id, "name": message.author_name}
    return {
        "message_id": message.external_message_id,
        "author": author,
        "timestamp": message.sent_at.isoformat() if message.sent_at else None,
        "text": message.text,
        "quote": message.quote,
        "attachments": _attachments_dict(message.attachments),
    }


def _case_source_messages(db: Session, case_id: uuid.UUID) -> list[dict[str, Any]]:
    messages = db.scalars(
        select(InboundMessage)
        .join(CaseMessage, CaseMessage.message_id == InboundMessage.id)
        .where(CaseMessage.case_id == case_id)
        .order_by(
            func.coalesce(InboundMessage.sent_at, InboundMessage.created_at),
            InboundMessage.created_at,
            InboundMessage.id,
        )
        .limit(MAX_CASE_MESSAGES)
    ).all()
    return [
        {
            "message_id": message.external_message_id,
            "author": message.author_name or message.author_external_id,
            "timestamp": message.sent_at.isoformat() if message.sent_at else None,
            "text": message.text,
        }
        for message in messages
    ]


def _quote_candidates(quote: dict[str, Any] | None) -> set[str]:
    if not isinstance(quote, dict):
        return set()
    candidates: set[str] = set()
    for key in ("message_id", "id", "external_message_id", "messageId", "externalMessageId"):
        value = quote.get(key)
        if isinstance(value, str) and value:
            candidates.add(value)
    return candidates


def _awaiting_case_context(
    db: Session,
    company: Company,
    chat: Chat,
    quote: dict[str, Any] | None,
) -> dict[str, Any] | None:
    awaiting_cases = list(
        db.scalars(
            select(Case)
            .where(
                Case.company_id == company.id,
                Case.chat_id == chat.id,
                Case.status == CaseStatus.awaiting_clarification,
            )
            .order_by(Case.created_at.desc())
        ).all()
    )
    if not awaiting_cases:
        return None
    selected = awaiting_cases[0]
    quote_ids = _quote_candidates(quote)
    if quote_ids:
        matched = db.scalar(
            select(OutboundMessage)
            .where(
                OutboundMessage.case_id.in_([case.id for case in awaiting_cases]),
                OutboundMessage.external_message_id.in_(quote_ids),
            )
            .limit(1)
        )
        if matched is not None and matched.case_id is not None:
            for case in awaiting_cases:
                if case.id == matched.case_id:
                    selected = case
                    break

    category = db.get(Category, selected.category_id) if selected.category_id else None
    subcategory = db.get(Subcategory, selected.subcategory_id) if selected.subcategory_id else None
    return {
        "id": str(selected.id),
        "summary": selected.summary,
        "status": selected.status.value,
        "category": category.code if category is not None else None,
        "subcategory": subcategory.code if subcategory is not None else None,
        "required_data": list(selected.required_data or []),
        "missing_data": list(selected.missing_data or []),
        "urgency": selected.urgency.value if selected.urgency is not None else None,
        "confidence": selected.confidence,
        "recommended_action": (
            selected.recommended_action.value if selected.recommended_action else None
        ),
        "messages": _case_source_messages(db, selected.id),
    }


def build_bundle_context(
    db: Session,
    messages: list[InboundMessage],
    chat: Chat,
    company: Company,
) -> dict[str, Any]:
    """Построить контекст пакета сообщений для классификатора (до маскирования)."""
    message_ids = [message.id for message in messages]
    if messages:
        channel = messages[0].channel
        external_chat_id = messages[0].external_chat_id
        quote = messages[-1].quote
    else:
        channel = chat.channel
        external_chat_id = chat.external_chat_id
        quote = None

    stmt = select(InboundMessage).where(
        InboundMessage.channel == channel,
        InboundMessage.external_chat_id == external_chat_id,
    )
    if message_ids:
        stmt = stmt.where(InboundMessage.id.not_in(message_ids))
    recent = db.scalars(
        stmt.order_by(
            InboundMessage.sent_at.desc().nullslast(),
            InboundMessage.created_at.desc(),
        ).limit(MAX_RECENT_MESSAGES)
    ).all()
    recent_messages = [
        {
            "direction": item.direction.value,
            "author": item.author_name or item.author_external_id,
            "text": item.text,
            "quote": item.quote,
        }
        for item in reversed(list(recent))
    ]
    current_messages = [_current_message_dict(message) for message in messages]
    awaiting_case = _awaiting_case_context(db, company, chat, quote)
    return {
        "company": {
            "id": str(company.id),
            "name": company.name,
            "slug": company.slug,
        },
        "chat": {
            "id": str(chat.id),
            "channel": chat.channel.value,
            "external_chat_id": chat.external_chat_id,
            "title": chat.title,
        },
        "categories": _categories_directory(db, company.id),
        "recent_messages": recent_messages,
        "related_cases": _company_cases(db, company),
        "current_message": current_messages[0] if current_messages else {},
        "current_messages": current_messages,
        "bundle_size": len(current_messages),
        "awaiting_case": awaiting_case,
        "available_actions": [action.value for action in RecommendedAction],
        "available_statuses": [status.value for status in CaseStatus],
        "message_classes": [message_class.value for message_class in MessageClass],
    }


def build_context(
    db: Session,
    message: InboundMessage,
    chat: Chat,
    company: Company,
) -> dict[str, Any]:
    """Построить полный контекст одного сообщения (обёртка над build_bundle_context)."""
    return build_bundle_context(db, [message], chat, company)


def build_context_from_text(db: Session, company: Company, text: str) -> dict[str, Any]:
    """Упрощённый контекст для оценки классификатора без создания сообщений."""
    current_message = {
        "message_id": None,
        "author": None,
        "timestamp": datetime.now(UTC).isoformat(),
        "text": text,
        "quote": None,
        "attachments": [],
    }
    return {
        "company": {
            "id": str(company.id),
            "name": company.name,
            "slug": company.slug,
        },
        "chat": None,
        "categories": _categories_directory(db, company.id),
        "recent_messages": [],
        "related_cases": _company_cases(db, company),
        "current_message": current_message,
        "current_messages": [current_message],
        "bundle_size": 1,
        "awaiting_case": None,
        "available_actions": [action.value for action in RecommendedAction],
        "available_statuses": [status.value for status in CaseStatus],
        "message_classes": [message_class.value for message_class in MessageClass],
    }
