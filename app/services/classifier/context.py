"""Сборка контекста для LLM-классификатора из БД."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Case,
    Category,
    Chat,
    Company,
    InboundMessage,
    RoutingRule,
    Subcategory,
)


def find_required_data_rule(
    db: Session,
    company_id: uuid.UUID,
    category_id: uuid.UUID,
    subcategory_id: uuid.UUID,
) -> RoutingRule | None:
    """Найти активное правило компании: сначала точное, затем с subcategory_id IS NULL."""
    exact = db.scalar(
        select(RoutingRule)
        .where(
            RoutingRule.company_id == company_id,
            RoutingRule.category_id == category_id,
            RoutingRule.subcategory_id == subcategory_id,
            RoutingRule.is_active.is_(True),
        )
        .order_by(RoutingRule.created_at)
        .limit(1)
    )
    if exact is not None:
        return exact
    return db.scalar(
        select(RoutingRule)
        .where(
            RoutingRule.company_id == company_id,
            RoutingRule.category_id == category_id,
            RoutingRule.subcategory_id.is_(None),
            RoutingRule.is_active.is_(True),
        )
        .order_by(RoutingRule.created_at)
        .limit(1)
    )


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
        select(Case).where(Case.company_id == company.id).order_by(Case.created_at.desc()).limit(10)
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


def _current_message_dict(message: InboundMessage) -> dict[str, Any]:
    attachments = []
    for attachment in message.attachments or []:
        if isinstance(attachment, dict):
            attachments.append(
                {
                    "name": attachment.get("name"),
                    "type": attachment.get("type"),
                }
            )
        else:
            attachments.append({"name": str(attachment), "type": None})
    author = None
    if message.author_name or message.author_external_id:
        author = {"id": message.author_external_id, "name": message.author_name}
    return {
        "message_id": message.external_message_id,
        "author": author,
        "timestamp": message.sent_at.isoformat() if message.sent_at else None,
        "text": message.text,
        "quote": message.quote,
        "attachments": attachments,
    }


def build_context(
    db: Session,
    message: InboundMessage,
    chat: Chat,
    company: Company,
) -> dict[str, Any]:
    """Построить полный контекст сообщения для классификатора (до маскирования)."""
    recent = db.scalars(
        select(InboundMessage)
        .where(
            InboundMessage.channel == message.channel,
            InboundMessage.external_chat_id == message.external_chat_id,
            InboundMessage.id != message.id,
        )
        .order_by(InboundMessage.sent_at.desc().nullslast(), InboundMessage.created_at.desc())
        .limit(10)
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
        "current_message": _current_message_dict(message),
    }


def build_context_from_text(db: Session, company: Company, text: str) -> dict[str, Any]:
    """Упрощённый контекст для оценки классификатора без создания сообщений."""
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
        "current_message": {
            "message_id": None,
            "author": None,
            "timestamp": datetime.now(UTC).isoformat(),
            "text": text,
            "quote": None,
            "attachments": [],
        },
    }
