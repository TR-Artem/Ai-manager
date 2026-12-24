"""Тесты очереди ручной проверки трекера: список, confirm/correct, dispatch."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.dispatch as dispatch_module
from app.models import (
    AuditLog,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    Employee,
    InboundMessage,
    ManualReviewItem,
    OutboxMessage,
    RawEvent,
    Subcategory,
    SystemSetting,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    MessageDirection,
    OutboxStatus,
    RecommendedAction,
    Urgency,
)
from app.services.dispatch import dispatch_case
from app.services.ingestion import process_raw_event
from app.services.outbox import process_outbox_item


class _FakeBitrix:
    def __init__(self) -> None:
        self.tasks: dict[int, dict[str, Any]] = {}
        self.next_id = 1000

    def list_tasks(self, filters=None, *, limit=50, offset=0):
        result = []
        for task in self.tasks.values():
            matches = True
            for key, value in (filters or {}).items():
                if key.startswith("UF_"):
                    matches = matches and str(task["ufFields"].get(key)) == str(value)
            if matches:
                result.append(task)
        return result[offset : offset + limit]

    def add_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        task_id = self.next_id
        self.next_id += 1
        task = {
            "id": task_id,
            "title": fields.get("TITLE"),
            "description": fields.get("DESCRIPTION"),
            "responsibleId": fields.get("RESPONSIBLE_ID"),
            "createdBy": fields.get("CREATED_BY"),
            "deadline": fields.get("DEADLINE"),
            "priority": fields.get("PRIORITY", 1),
            "status": 2,
            "tags": fields.get("TAGS", []),
            "ufCrmTask": fields.get("UF_CRM_TASK", []),
            "ufFields": {k: v for k, v in fields.items() if k.startswith("UF_")},
        }
        self.tasks[task_id] = task
        return task


def _company(db: Session) -> Company:
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    return company


def _chat(db: Session) -> Chat:
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert chat is not None
    return chat


def _set_mode(db: Session, mode: str) -> None:
    setting = db.get(SystemSetting, "default_automation_mode")
    assert setting is not None
    setting.value = mode
    db.commit()


def _set_window_zero(db: Session) -> None:
    company = _company(db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    db.commit()


def _ingest(db: Session, text: str, message_id: str | None = None) -> InboundMessage:
    message_id = message_id or f"msg-{uuid.uuid4().hex[:10]}"
    payload = {
        "event_id": f"evt-{message_id}",
        "channel": "telegram",
        "chat_id": "tg-demo-001",
        "chat_type": "group",
        "message_id": message_id,
        "author": {"id": "client-1", "name": "Иван"},
        "direction": "inbound",
        "type": "text",
        "text": text,
        "quote": None,
        "attachments": [],
        "timestamp": datetime.now(UTC).isoformat(),
    }
    raw_event = RawEvent(
        idempotency_key=f"telegram:tg-demo-001:{message_id}",
        channel=Channel.telegram,
        external_event_id=payload["event_id"],
        external_chat_id="tg-demo-001",
        external_message_id=message_id,
        payload=payload,
        status=EventStatus.received,
    )
    db.add(raw_event)
    db.commit()
    process_raw_event(db, raw_event.id)
    db.commit()
    message = db.scalar(
        select(InboundMessage).where(InboundMessage.external_message_id == message_id)
    )
    assert message is not None
    return message


def _pending_flush(db: Session) -> OutboxMessage:
    items = db.scalars(
        select(OutboxMessage)
        .where(
            OutboxMessage.topic == "chat.group.flush",
            OutboxMessage.status == OutboxStatus.pending,
        )
        .order_by(OutboxMessage.created_at)
    ).all()
    assert items
    return items[-1]


def _process_outbox(db: Session, outbox: OutboxMessage) -> None:
    outbox.status = OutboxStatus.processing
    outbox.attempts = (outbox.attempts or 0) + 1
    outbox.next_attempt_at = datetime.now(UTC) + timedelta(seconds=300)
    db.commit()
    process_outbox_item(db, outbox.id)
    db.refresh(outbox)


def _create_low_confidence_review(db: Session) -> tuple[Case, ManualReviewItem]:
    _set_mode(db, "auto")
    _set_window_zero(db)
    _ingest(db, "Сделайте как в прошлый раз")
    outbox = _pending_flush(db)
    _process_outbox(db, outbox)
    case = db.scalar(select(Case))
    review = db.scalar(select(ManualReviewItem))
    assert case is not None and review is not None
    assert review.reason == ManualReviewReason.low_confidence
    return case, review


def _create_manual_mode_review(db: Session) -> tuple[Case, ManualReviewItem]:
    _set_mode(db, "manual")
    _set_window_zero(db)
    _ingest(
        db,
        "Здравствуйте, выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1",
    )
    outbox = _pending_flush(db)
    _process_outbox(db, outbox)
    case = db.scalar(select(Case))
    review = db.scalar(select(ManualReviewItem))
    assert case is not None and review is not None
    assert review.reason == ManualReviewReason.other
    return case, review


def _create_claim_review_directly(db: Session) -> ManualReviewItem:
    company = _company(db)
    chat = _chat(db)
    category = db.scalar(select(Category).where(Category.code == "prochee"))
    assert category is not None
    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id,
            Subcategory.code == "nestandartnye_obrashcheniya",
        )
    )
    assert subcategory is not None
    now = datetime.now(UTC)
    raw_event = RawEvent(
        idempotency_key=f"claim-{uuid.uuid4()}",
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"claim-msg-{uuid.uuid4().hex[:6]}",
        payload={},
        status=EventStatus.processed,
    )
    db.add(raw_event)
    db.flush()
    message = InboundMessage(
        raw_event_id=raw_event.id,
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"claim-msg-{uuid.uuid4().hex[:6]}",
        author_name="Иван",
        direction=MessageDirection.inbound,
        message_type="text",
        processing_status="classified",
        text="Это претензия, почему не выполнена задача?",
        sent_at=now,
    )
    db.add(message)
    db.flush()
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.classified,
        message_class=MessageClass.claim,
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary="Претензия клиента",
        required_data=[],
        missing_data=[],
        urgency=Urgency.high,
        confidence=0.88,
        recommended_action=RecommendedAction.escalate_human,
        reason="Претензия",
        classifier_version="classifier_v1",
        first_message_at=now,
        classified_at=now,
    )
    db.add(case)
    db.flush()
    message.case_id = case.id
    db.add(CaseMessage(case_id=case.id, message_id=message.id))
    db.commit()
    dispatch_case(db, case.id)
    db.commit()
    review = db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.reason == ManualReviewReason.claim_high_risk
        )
    )
    assert review is not None
    return review


def _csrf_from_page(client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200
    match = re.search(r'name="_csrf"\s+value="([^"]+)"', response.text)
    assert match, response.text[:500]
    return match.group(1)


def test_review_queue_lists_claim_first_and_filters(api_client, seeded_db: Session, login) -> None:
    _case, low_review = _create_low_confidence_review(seeded_db)
    claim_review = _create_claim_review_directly(seeded_db)
    login("tracker", "tracker")

    listing = api_client.get("/tracker/review")
    assert listing.status_code == 200
    text = listing.text
    assert "low_confidence" in text
    assert "claim_high_risk" in text
    assert "Сделайте как в прошлый раз" in text
    assert f"/tracker/review/{claim_review.id}" in text
    assert f"/tracker/review/{low_review.id}" in text
    assert text.index(f"/tracker/review/{claim_review.id}") < text.index(
        f"/tracker/review/{low_review.id}"
    )

    claim_only = api_client.get("/tracker/review", params={"reason": "claim_high_risk"})
    assert claim_only.status_code == 200
    assert f"/tracker/review/{claim_review.id}" in claim_only.text
    assert f"/tracker/review/{low_review.id}" not in claim_only.text

    company = _company(seeded_db)
    filtered = api_client.get("/tracker/review", params={"company_id": str(company.id)})
    assert filtered.status_code == 200
    assert f"/tracker/review/{low_review.id}" in filtered.text

    detail = api_client.get(f"/tracker/review/{low_review.id}")
    assert detail.status_code == 200
    assert "Сделайте как в прошлый раз" in detail.text
    assert "low_confidence" in detail.text
    assert claim_review.id != low_review.id


def test_resolve_confirm_sends_dispatch_once(api_client, seeded_db: Session, login) -> None:
    case, review = _create_manual_mode_review(seeded_db)
    token = login("manager", "manager")

    page = api_client.get(f"/tracker/review/{review.id}")
    assert page.status_code == 200
    assert "Здравствуйте, выставите счёт на оплату" in page.text
    token = _csrf_from_page(api_client, f"/tracker/review/{review.id}")

    response = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={
            "_csrf": token,
            "decision": "confirm",
            "comment": "Подтверждено трекером",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/tracker/review?resolved=1"
    seeded_db.refresh(review)
    seeded_db.refresh(case)
    assert review.status == ManualReviewStatus.resolved
    assert review.resolved_by is not None
    assert review.resolved_at is not None
    assert review.resolution["decision"] == "confirm"
    assert review.resolution["comment"] == "Подтверждено трекером"
    assert case.status == CaseStatus.classified
    assert "Подтверждено трекером" in (case.reason or "")
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch"))
    assert outbox is not None
    assert outbox.idempotency_key == f"case:{case.id}:dispatch:mr:{review.id}"
    assert outbox.payload == {
        "case_id": str(case.id),
        "force_action": "create_task",
        "manual_review_id": str(review.id),
        "assignee_override": None,
    }
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "manual_review_resolved"))
    assert audit is not None
    assert audit.actor_type == "user"

    # Повторное решение не дублирует outbox.
    repeat = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={"_csrf": token, "decision": "confirm"},
        follow_redirects=False,
    )
    assert repeat.status_code == 302
    assert "/tracker/review" in repeat.headers["location"]
    assert (
        len(
            seeded_db.scalars(
                select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch")
            ).all()
        )
        == 1
    )
    seeded_db.refresh(review)
    assert review.status == ManualReviewStatus.resolved


def test_resolve_correct_updates_case_and_assignee_override(
    api_client, seeded_db: Session, login, monkeypatch
) -> None:
    case, review = _create_low_confidence_review(seeded_db)
    backup = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 102))
    category = seeded_db.scalar(select(Category).where(Category.code == "realizaciya"))
    assert backup is not None and category is not None
    subcategory = seeded_db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "schet"
        )
    )
    assert subcategory is not None
    login("tracker", "tracker")
    token = _csrf_from_page(api_client, f"/tracker/review/{review.id}")

    response = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={
            "_csrf": token,
            "decision": "correct",
            "message_class": "task",
            "category_id": str(category.id),
            "subcategory_id": str(subcategory.id),
            "recommended_action": "create_task",
            "primary_employee_id": str(backup.id),
            "comment": "Клиент уточнил запрос",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    seeded_db.refresh(review)
    seeded_db.refresh(case)
    assert review.status == ManualReviewStatus.resolved
    assert review.resolution["decision"] == "correct"
    assert review.resolution["primary_employee_override"] == str(backup.id)
    assert review.resolution["comment"] == "Клиент уточнил запрос"
    changes = review.resolution["changes"]
    assert changes["message_class"] == {"from": "ambiguous", "to": "task"}
    assert changes["category_id"]["to"] == str(category.id)
    assert changes["subcategory_id"]["to"] == str(subcategory.id)
    assert changes["recommended_action"] == {"from": "escalate_human", "to": "create_task"}
    assert case.message_class == MessageClass.task
    assert case.category_id == category.id
    assert case.subcategory_id == subcategory.id
    assert case.recommended_action == RecommendedAction.create_task
    assert case.required_data == ["amount", "counterparty", "basis"]
    assert case.missing_data == []
    assert case.status == CaseStatus.classified
    assert "Клиент уточнил запрос" in (case.reason or "")

    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch"))
    assert outbox is not None
    assert outbox.idempotency_key == f"case:{case.id}:dispatch:mr:{review.id}"
    assert outbox.payload["force_action"] == "create_task"
    assert outbox.payload["manual_review_id"] == str(review.id)
    assert outbox.payload["assignee_override"] == str(backup.id)

    fake_bitrix = _FakeBitrix()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake_bitrix)
    _process_outbox(seeded_db, outbox)
    seeded_db.refresh(case)
    assert case.status == CaseStatus.transferred_to_crm
    assert case.bitrix_task_id is not None
    assert len(fake_bitrix.tasks) == 1
    task = next(iter(fake_bitrix.tasks.values()))
    assert task["responsibleId"] == 102


def test_resolve_invalid_ai_output_requires_fields(api_client, seeded_db: Session, login) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    now = datetime.now(UTC)
    raw_event = RawEvent(
        idempotency_key=f"invalid-{uuid.uuid4()}",
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id=f"invalid-msg-{uuid.uuid4().hex[:6]}",
        payload={
            "channel": "telegram",
            "chat_id": chat.external_chat_id,
            "message_id": "invalid-1",
            "text": "Непонятное сообщение",
            "author": {"id": "c1", "name": "Иван"},
            "timestamp": now.isoformat(),
        },
        status=EventStatus.manual_review,
    )
    seeded_db.add(raw_event)
    seeded_db.flush()
    message = InboundMessage(
        raw_event_id=raw_event.id,
        channel=Channel.telegram,
        external_chat_id=chat.external_chat_id,
        external_message_id="invalid-1",
        author_name="Иван",
        direction=MessageDirection.inbound,
        message_type="text",
        processing_status="manual_review",
        text="Непонятное сообщение",
        sent_at=now,
    )
    seeded_db.add(message)
    seeded_db.flush()
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.error_manual_review,
        required_data=[],
        missing_data=[],
        ai_output={"raw_output": "not json"},
        classifier_version="classifier_v1",
        first_message_at=now,
    )
    seeded_db.add(case)
    seeded_db.flush()
    message.case_id = case.id
    seeded_db.add(CaseMessage(case_id=case.id, message_id=message.id))
    review = ManualReviewItem(
        case_id=case.id,
        raw_event_id=raw_event.id,
        reason=ManualReviewReason.invalid_ai_output,
        status=ManualReviewStatus.open,
        proposed_payload={"errors": ["invalid_json"], "raw_output": "not json"},
    )
    seeded_db.add(review)
    seeded_db.commit()

    login("admin", "admin")
    token = _csrf_from_page(api_client, f"/tracker/review/{review.id}")

    # Confirm без полей классификации для кейса без заполненных полей → 400.
    missing = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={"_csrf": token, "decision": "confirm"},
        follow_redirects=False,
    )
    assert missing.status_code == 400
    assert "Выберите корректный класс" in missing.text
    seeded_db.refresh(review)
    assert review.status == ManualReviewStatus.open

    category = seeded_db.scalar(select(Category).where(Category.code == "realizaciya"))
    assert category is not None
    subcategory = seeded_db.scalar(
        select(Subcategory).where(Subcategory.category_id == category.id, Subcategory.code == "akt")
    )
    assert subcategory is not None
    response = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={
            "_csrf": token,
            "decision": "confirm",
            "message_class": "task",
            "category_id": str(category.id),
            "subcategory_id": str(subcategory.id),
            "recommended_action": "create_task",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    seeded_db.refresh(review)
    seeded_db.refresh(case)
    assert review.status == ManualReviewStatus.resolved
    assert case.message_class == MessageClass.task
    assert case.category_id == category.id
    assert case.subcategory_id == subcategory.id
    assert case.recommended_action == RecommendedAction.create_task
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch"))
    assert outbox is not None
    assert outbox.payload["force_action"] == "create_task"


def test_assignee_override_unavailable_falls_back_to_rule_assignee(
    api_client, seeded_db: Session, login, monkeypatch
) -> None:
    case, review = _create_low_confidence_review(seeded_db)
    manager = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 103))
    category = seeded_db.scalar(select(Category).where(Category.code == "realizaciya"))
    assert manager is not None and category is not None
    subcategory = seeded_db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "schet"
        )
    )
    assert subcategory is not None
    manager.is_available = False
    seeded_db.commit()
    login("admin", "admin")
    token = _csrf_from_page(api_client, f"/tracker/review/{review.id}")
    response = api_client.post(
        f"/tracker/review/{review.id}/resolve",
        data={
            "_csrf": token,
            "decision": "correct",
            "message_class": "task",
            "category_id": str(category.id),
            "subcategory_id": str(subcategory.id),
            "recommended_action": "create_task",
            "primary_employee_id": str(manager.id),
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch"))
    assert outbox is not None
    fake_bitrix = _FakeBitrix()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake_bitrix)
    _process_outbox(seeded_db, outbox)
    task = next(iter(fake_bitrix.tasks.values()))
    assert task["responsibleId"] == 101
