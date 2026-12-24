"""Проверка seed-данных (идемпотентность, состав) и ограничений БД."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.seed import seed
from app.models import (
    Category,
    Chat,
    Company,
    Department,
    Employee,
    MessageTemplate,
    RawEvent,
    RoutingRule,
    Subcategory,
    SystemSetting,
)
from app.models.enums import Channel


def _count(db: Session, model) -> int:
    return len(db.scalars(select(model)).all())


def test_seed_idempotent(db_session: Session) -> None:
    seed(db_session)
    before = {
        Department: _count(db_session, Department),
        Employee: _count(db_session, Employee),
        Category: _count(db_session, Category),
        Subcategory: _count(db_session, Subcategory),
        Company: _count(db_session, Company),
        Chat: _count(db_session, Chat),
        RoutingRule: _count(db_session, RoutingRule),
        MessageTemplate: _count(db_session, MessageTemplate),
        SystemSetting: _count(db_session, SystemSetting),
    }

    seed(db_session)

    for model, expected in before.items():
        assert _count(db_session, model) == expected


def test_seed_composition(db_session: Session) -> None:
    seed(db_session)

    company = db_session.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    assert company.name == "ООО Ромашка"

    chats = db_session.scalars(select(Chat).where(Chat.company_id == company.id)).all()
    assert len(chats) == 2
    assert {(c.channel, c.external_chat_id) for c in chats} == {
        (Channel.telegram, "tg-demo-001"),
        (Channel.max, "max-demo-001"),
    }

    assert _count(db_session, Category) == 10

    rule = db_session.scalar(select(RoutingRule).where(RoutingRule.company_id == company.id))
    assert rule is not None
    assert rule.sla_minutes == 120
    assert rule.required_data == ["amount", "counterparty", "basis"]


def test_chat_unique_constraint(db_session: Session) -> None:
    seed(db_session)
    company = db_session.scalar(select(Company).where(Company.slug == "romashka"))

    db_session.add(
        Chat(company_id=company.id, channel=Channel.telegram, external_chat_id="tg-demo-001")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_raw_event_idempotency_key_unique(db_session: Session) -> None:
    db_session.add(RawEvent(idempotency_key="dup-key", payload={"n": 1}))
    db_session.commit()

    db_session.add(RawEvent(idempotency_key="dup-key", payload={"n": 2}))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
