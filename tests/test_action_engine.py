"""Тесты клиента Mock Bitrix24 и action engine (dispatch_case)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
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
    Department,
    Employee,
    InboundMessage,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
    RawEvent,
    RoutingRule,
    Subcategory,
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
from app.services.bitrix_client import (
    BitrixClient,
    BitrixPermanentError,
    BitrixTransientError,
)
from app.services.dispatch import dispatch_case
from app.services.outbox import claim_pending, process_outbox_item
from app.services.routing import find_routing_rule
from app.services.sla import add_working_minutes, get_working_hours


class FakeBitrixClient:
    """In-memory замена BitrixClient для тестов action engine."""

    def __init__(self) -> None:
        self.tasks: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.next_task_id = 1000
        self.next_comment_id = 1
        self.calls: list[tuple[str, Any]] = []
        self.add_task_error: Exception | None = None
        self.list_error: Exception | None = None
        self.get_task_error: Exception | None = None
        self.add_comment_error: Exception | None = None

    def add_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("add_task", fields))
        if self.add_task_error is not None:
            raise self.add_task_error
        task_id = self.next_task_id
        self.next_task_id += 1
        uf_fields = {key: value for key, value in fields.items() if key.startswith("UF_")}
        task = {
            "id": task_id,
            "title": fields.get("TITLE"),
            "description": fields.get("DESCRIPTION"),
            "responsibleId": fields.get("RESPONSIBLE_ID"),
            "createdBy": fields.get("CREATED_BY"),
            "deadline": fields.get("DEADLINE"),
            "priority": fields.get("PRIORITY", 1),
            "status": 2,
            "tags": list(fields.get("TAGS") or []),
            "ufCrmTask": list(fields.get("UF_CRM_TASK") or []),
            "ufFields": uf_fields,
        }
        self.tasks[task_id] = task
        return task

    def update_task(self, task_id: int | str, fields: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("update_task", (task_id, fields)))
        task = self.get_task(task_id)
        for key, value in fields.items():
            if key.startswith("UF_"):
                task["ufFields"][key] = value
        return task

    def get_task(self, task_id: int | str) -> dict[str, Any]:
        self.calls.append(("get_task", task_id))
        if self.get_task_error is not None:
            raise self.get_task_error
        task_id_int = int(task_id)
        if task_id_int not in self.tasks:
            raise BitrixPermanentError("TASK_NOT_FOUND", code="TASK_NOT_FOUND", status_code=404)
        return self.tasks[task_id_int]

    def list_tasks(
        self,
        filters: dict[str, Any] | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_tasks", filters))
        if self.list_error is not None:
            raise self.list_error
        result = []
        for task in self.tasks.values():
            matches = True
            for key, value in (filters or {}).items():
                if key.startswith("UF_"):
                    matches = matches and str(task["ufFields"].get(key)) == str(value)
            if matches:
                result.append(task)
        return result[offset : offset + limit]

    def add_comment(self, task_id: int | str, author_id: int, message: str) -> int:
        self.calls.append(("add_comment", (task_id, author_id, message)))
        if self.add_comment_error is not None:
            raise self.add_comment_error
        task_id_int = int(task_id)
        if task_id_int not in self.tasks:
            raise BitrixPermanentError("TASK_NOT_FOUND", code="TASK_NOT_FOUND", status_code=404)
        comment_id = self.next_comment_id
        self.next_comment_id += 1
        self.comments.setdefault(task_id_int, []).append(
            {
                "id": comment_id,
                "taskId": task_id_int,
                "authorId": author_id,
                "postMessage": message,
            }
        )
        return comment_id

    def get_comments(self, task_id: int | str) -> list[dict[str, Any]]:
        self.calls.append(("get_comments", task_id))
        return list(self.comments.get(int(task_id), []))


@pytest.fixture()
def fake_bitrix(monkeypatch) -> FakeBitrixClient:
    fake = FakeBitrixClient()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake)
    return fake


def _refs(db: Session, category_code: str, subcategory_code: str):
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    category = db.scalar(select(Category).where(Category.code == category_code))
    assert category is not None
    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == subcategory_code
        )
    )
    assert subcategory is not None
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel.telegram, Chat.external_chat_id == "tg-demo-001")
    )
    assert chat is not None
    return company, category, subcategory, chat


def _make_case(
    db: Session,
    *,
    action: RecommendedAction = RecommendedAction.create_task,
    message_class: MessageClass = MessageClass.task,
    category_code: str = "realizaciya",
    subcategory_code: str = "schet",
    status: CaseStatus = CaseStatus.classified,
    missing_data: list[str] | None = None,
    required_data: list[str] | None = None,
    summary: str = "Клиент просит выставить счёт",
    texts: tuple[str, ...] = ("Выставите счёт на оплату, сумма 10000, контрагент ООО Ромашка",),
    related_case_id: uuid.UUID | None = None,
    bitrix_task_id: int | None = None,
    reason: str = "Явная просьба выставить счёт",
) -> Case:
    company, category, subcategory, chat = _refs(db, category_code, subcategory_code)
    if required_data is None:
        rule = find_routing_rule(db, company.id, category.id, subcategory.id)
        required_data = list(rule.required_data) if rule is not None else []
    now = datetime.now(UTC)
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=status,
        message_class=message_class,
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary=summary,
        required_data=required_data,
        missing_data=list(missing_data or []),
        urgency=Urgency.normal,
        confidence=0.95,
        recommended_action=action,
        reason=reason,
        related_case_id=related_case_id,
        classifier_version="classifier_v1",
        first_message_at=now,
        classified_at=now,
        bitrix_task_id=bitrix_task_id,
    )
    db.add(case)
    db.flush()
    for index, text in enumerate(texts):
        raw_event = RawEvent(
            idempotency_key=f"key-{uuid.uuid4()}",
            channel=Channel.telegram,
            external_chat_id=chat.external_chat_id,
            external_message_id=f"ext-{uuid.uuid4()}",
            payload={},
            status=EventStatus.processed,
        )
        db.add(raw_event)
        db.flush()
        message = InboundMessage(
            raw_event_id=raw_event.id,
            case_id=case.id,
            channel=Channel.telegram,
            external_chat_id=chat.external_chat_id,
            external_message_id=f"msg-{case.id.hex[:8]}-{index}-{uuid.uuid4().hex[:6]}",
            author_name="Иван",
            direction=MessageDirection.inbound,
            message_type="text",
            processing_status="classified",
            text=text,
            sent_at=now,
        )
        db.add(message)
        db.flush()
        db.add(CaseMessage(case_id=case.id, message_id=message.id))
    db.commit()
    db.refresh(case)
    return case


def _first_message(db: Session, case: Case) -> InboundMessage:
    message = db.scalar(
        select(InboundMessage)
        .join(CaseMessage, CaseMessage.message_id == InboundMessage.id)
        .where(CaseMessage.case_id == case.id)
        .order_by(InboundMessage.created_at)
        .limit(1)
    )
    assert message is not None
    return message


def _dispatch_outbox(db: Session, case: Case, **payload_extra: Any) -> OutboxMessage:
    payload = {
        "case_id": str(case.id),
        "force_action": None,
        "manual_review_id": None,
        **payload_extra,
    }
    item = OutboxMessage(
        topic="case.dispatch",
        aggregate_type="case",
        aggregate_id=case.id,
        idempotency_key=f"case:{case.id}:dispatch:{uuid.uuid4()}",
        payload=payload,
        status=OutboxStatus.pending,
        attempts=0,
        max_attempts=5,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    db.add(item)
    db.commit()
    return item


def test_create_task_full_fields_and_confirmation(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        missing_data=[],
        required_data=["amount", "counterparty", "basis"],
        texts=("Выставите счёт на оплату, сумма 10000, контрагент ООО Ромашка", "Договор 7"),
    )
    first = _first_message(seeded_db, case)
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)

    assert len(fake_bitrix.tasks) == 1
    task = next(iter(fake_bitrix.tasks.values()))
    add_fields = next(payload for name, payload in fake_bitrix.calls if name == "add_task")
    assert add_fields["RESPONSIBLE_ID"] == 101
    assert add_fields["CREATED_BY"] == 900
    assert add_fields["PRIORITY"] == 1
    assert add_fields["DEADLINE"] == case.sla_due_at.isoformat()
    assert case.sla_due_at is not None
    assert case.transferred_at is not None
    expected_sla = add_working_minutes(case.transferred_at, 120, get_working_hours(seeded_db))
    assert case.sla_due_at == expected_sla
    assert case.assignee_employee_id is not None
    assert case.department_id is not None
    assert "ООО Ромашка" in add_fields["TITLE"]
    assert "Клиент просит выставить счёт" in add_fields["TITLE"]
    assert len(add_fields["TITLE"]) <= 255
    description = add_fields["DESCRIPTION"]
    assert "Клиент просит выставить счёт" in description
    assert "Класс: task" in description
    assert "Уверенность: 0.95" in description
    assert "Исходные сообщения:" in description
    assert "Выставите счёт на оплату" in description
    assert "Договор 7" in description
    assert "ООО Ромашка" in description
    assert "telegram / tg-demo-001" in description
    assert "Создано AI-диспетчером, требуется проверка специалистом" in description
    assert add_fields["TAGS"] == [
        "ai-created",
        f"case:{case.id}",
        "category:realizaciya",
        "classifier:classifier_v1",
    ]
    assert add_fields["UF_AI_CASE_ID"] == str(case.id)
    assert add_fields["UF_AI_CATEGORY"] == "realizaciya"
    assert add_fields["UF_AI_SUBCATEGORY"] == "schet"
    assert add_fields["UF_AI_CLASSIFIER_VERSION"] == "classifier_v1"
    assert add_fields["UF_AI_CREATED"] is True
    assert add_fields["UF_AI_CHANNEL"] == "telegram"
    assert add_fields["UF_AI_CHAT_ID"] == "tg-demo-001"
    assert add_fields["UF_AI_MESSAGE_ID"] == first.external_message_id
    assert "UF_AI_ATTACHMENTS" not in add_fields
    assert add_fields["UF_CRM_TASK"] == ["CO:1"]
    assert task["ufFields"]["UF_AI_CASE_ID"] == str(case.id)

    assert case.bitrix_task_id == task["id"]
    assert case.status == CaseStatus.transferred_to_crm
    assert case.transferred_at is not None
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "task_created"))
    assert audit is not None
    assert audit.details["task_id"] == task["id"]
    assert audit.details["assignee_bitrix_user_id"] == 101
    assert audit.details["rule_id"]

    outbound = seeded_db.scalar(select(OutboundMessage))
    assert outbound is not None
    assert outbound.case_id == case.id
    assert outbound.idempotency_key == f"outbound:{case.id}:confirmation"
    assert outbound.text == "Здравствуйте! Ваше обращение зарегистрировано и передано в работу."
    assert outbound.status == "pending"
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "outbound.send"))
    assert outbox is not None
    assert outbox.payload == {"outbound_message_id": str(outbound.id)}
    assert outbox.idempotency_key == f"outbound-send:{outbound.id}"

    # Повторный вызов не создаёт вторую задачу и второе подтверждение.
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    assert len(fake_bitrix.tasks) == 1
    assert len(seeded_db.scalars(select(OutboundMessage)).all()) == 1
    assert (
        len(
            seeded_db.scalars(
                select(OutboxMessage).where(OutboxMessage.topic == "outbound.send")
            ).all()
        )
        == 1
    )


def test_create_task_reuses_task_by_uf_ai_case_id(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(seeded_db, missing_data=[])
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    task_id = case.bitrix_task_id
    assert task_id is not None
    # Имитируем откат БД после создания задачи в Битрикс24.
    case.bitrix_task_id = None
    case.status = CaseStatus.classified
    case.transferred_at = None
    seeded_db.commit()

    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.bitrix_task_id == task_id
    assert len(fake_bitrix.tasks) == 1
    list_calls = [call for call in fake_bitrix.calls if call[0] == "list_tasks"]
    assert any(call[1] == {"UF_AI_CASE_ID": str(case.id)} for call in list_calls)


def test_consultation_uses_consultation_confirmation(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        message_class=MessageClass.consultation,
        action=RecommendedAction.create_task,
        category_code="konsultacii",
        subcategory_code="nalogovye",
        summary="Консультация по налогам",
        texts=("Какой налог платить при УСН?",),
    )
    # Добавим правило для консультаций, чтобы проверить подтверждение консультации.
    company, category, subcategory, _chat = _refs(seeded_db, "konsultacii", "nalogovye")
    employee = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    assert employee is not None
    department = seeded_db.get(Department, category.department_id)
    assert department is not None
    seeded_db.add(
        RoutingRule(
            company_id=company.id,
            category_id=category.id,
            subcategory_id=subcategory.id,
            department_id=department.id,
            primary_employee_id=employee.id,
            backup_employee_id=None,
            sla_minutes=60,
            priority=Urgency.normal,
            required_data=[],
            is_active=True,
        )
    )
    seeded_db.commit()
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    outbound = seeded_db.scalar(select(OutboundMessage))
    assert outbound is not None
    assert outbound.text == (
        "Здравствуйте! Ваше обращение принято и передано профильному специалисту."
    )
    assert (
        "Консультация: ответ согласует специалист"
        in next(iter(fake_bitrix.tasks.values()))["description"]
    )


def test_clarify_client_sends_missing_data_and_is_idempotent(
    seeded_db: Session, fake_bitrix
) -> None:
    case = _make_case(
        seeded_db,
        action=RecommendedAction.clarify_client,
        missing_data=["amount", "counterparty", "basis"],
        required_data=["amount", "counterparty", "basis"],
        texts=("Выставите счёт на оплату",),
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.awaiting_clarification
    assert fake_bitrix.tasks == {}
    outbound = seeded_db.scalar(select(OutboundMessage))
    assert outbound is not None
    assert outbound.idempotency_key == f"outbound:{case.id}:clarification"
    assert outbound.text == (
        "Здравствуйте! Чтобы корректно обработать обращение, уточните, пожалуйста: "
        "сумма, контрагент, основание."
    )
    outbox = seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "outbound.send"))
    assert outbox is not None
    assert outbox.payload == {"outbound_message_id": str(outbound.id)}
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "clarification_sent"))
    assert audit is not None
    assert audit.details["missing_data"] == ["amount", "counterparty", "basis"]

    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    assert len(seeded_db.scalars(select(OutboundMessage)).all()) == 1
    assert (
        len(
            seeded_db.scalars(
                select(OutboxMessage).where(OutboxMessage.topic == "outbound.send")
            ).all()
        )
        == 1
    )
    assert fake_bitrix.tasks == {}


def test_clarify_client_without_missing_data_goes_manual(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        action=RecommendedAction.clarify_client,
        missing_data=[],
        required_data=["amount", "counterparty", "basis"],
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.other
    assert review.proposed_payload["reason"] == "missing_data_empty"
    assert seeded_db.scalars(select(OutboundMessage)).all() == []
    assert fake_bitrix.tasks == {}


def test_append_addition_adds_comment_once(seeded_db: Session, fake_bitrix) -> None:
    parent = _make_case(seeded_db, status=CaseStatus.transferred_to_crm, bitrix_task_id=1000)
    fake_bitrix.tasks[1000] = {"id": 1000, "status": 2, "ufFields": {}}
    child = _make_case(
        seeded_db,
        action=RecommendedAction.append_to_case,
        message_class=MessageClass.addition,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        related_case_id=parent.id,
        summary="Дополнение к обращению",
        texts=("Дополнительно: сумма 50000, договор 12",),
    )
    dispatch_case(seeded_db, child.id)
    seeded_db.commit()
    seeded_db.refresh(child)
    comments = fake_bitrix.comments.get(1000, [])
    assert len(comments) == 1
    assert comments[0]["authorId"] == 900
    assert f"[ai-case:{child.id}]" in comments[0]["postMessage"]
    assert "Дополнение:" in comments[0]["postMessage"]
    assert "сумма 50000" in comments[0]["postMessage"]
    assert "summary: Дополнение к обращению" in comments[0]["postMessage"]
    assert child.status == CaseStatus.closed
    assert child.closed_at is not None
    assert child.result_action == "comment_added"
    assert child.related_case_id == parent.id
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "case_comment_added"))
    assert audit is not None
    assert audit.details["comment_id"] == comments[0]["id"]

    dispatch_case(seeded_db, child.id)
    seeded_db.commit()
    assert len(fake_bitrix.comments.get(1000, [])) == 1


def test_append_without_related_or_parent_task_goes_manual(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        action=RecommendedAction.append_to_case,
        message_class=MessageClass.addition,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        related_case_id=None,
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.unclear_link
    assert review.proposed_payload["reason"] == "related_case_missing"

    parent_without_task = _make_case(seeded_db, status=CaseStatus.classified, bitrix_task_id=None)
    child = _make_case(
        seeded_db,
        action=RecommendedAction.append_to_case,
        message_class=MessageClass.addition,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        related_case_id=parent_without_task.id,
    )
    dispatch_case(seeded_db, child.id)
    seeded_db.commit()
    seeded_db.refresh(child)
    assert child.status == CaseStatus.error_manual_review
    reviews = seeded_db.scalars(
        select(ManualReviewItem).where(ManualReviewItem.case_id == child.id)
    ).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.unclear_link
    assert reviews[0].proposed_payload["reason"] == "related_has_no_task"
    assert fake_bitrix.comments == {}


@pytest.mark.parametrize(
    ("status_code", "expected_label"),
    [(2, "новая"), (3, "в работе"), (4, "ожидает проверки"), (5, "выполнена"), (6, "отложена")],
)
def test_append_clarification_sends_bitrix_status(
    seeded_db: Session, fake_bitrix, status_code: int, expected_label: str
) -> None:
    parent = _make_case(seeded_db, status=CaseStatus.transferred_to_crm, bitrix_task_id=1000)
    fake_bitrix.tasks[1000] = {"id": 1000, "status": status_code, "ufFields": {}}
    child = _make_case(
        seeded_db,
        action=RecommendedAction.append_to_case,
        message_class=MessageClass.clarification,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        related_case_id=parent.id,
        texts=("Когда будет готов документ?",),
    )
    dispatch_case(seeded_db, child.id)
    seeded_db.commit()
    seeded_db.refresh(child)
    outbound = seeded_db.scalar(select(OutboundMessage).where(OutboundMessage.case_id == child.id))
    assert outbound is not None
    assert outbound.idempotency_key == f"outbound:{child.id}:status_reply"
    assert outbound.text == f"Здравствуйте! Статус обращения: {expected_label}."
    assert outbound.status == "pending"
    assert child.status == CaseStatus.closed
    assert child.closed_at is not None
    assert child.result_action == "status_reported"
    assert child.related_case_id == parent.id
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "status_reply_sent"))
    assert audit is not None
    assert audit.details["status_label"] == expected_label


def test_append_clarification_unknown_status_does_not_fail(seeded_db: Session, fake_bitrix) -> None:
    parent = _make_case(seeded_db, status=CaseStatus.transferred_to_crm, bitrix_task_id=1000)
    fake_bitrix.tasks[1000] = {"id": 1000, "status": 99, "ufFields": {}}
    child = _make_case(
        seeded_db,
        action=RecommendedAction.append_to_case,
        message_class=MessageClass.clarification,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        related_case_id=parent.id,
    )
    dispatch_case(seeded_db, child.id)
    seeded_db.commit()
    outbound = seeded_db.scalar(select(OutboundMessage))
    assert outbound is not None
    assert outbound.text == "Здравствуйте! Статус обращения: статус 99."


def test_escalate_human_claim_creates_claim_high_risk_review(
    seeded_db: Session, fake_bitrix
) -> None:
    manager = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 103))
    assert manager is not None
    case = _make_case(
        seeded_db,
        action=RecommendedAction.escalate_human,
        message_class=MessageClass.claim,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        summary="Претензия клиента",
        texts=("Почему не выполнена задача? Это уже претензия",),
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.claim_high_risk
    assert review.assigned_to == manager.id
    assert review.status == ManualReviewStatus.open
    assert review.proposed_payload["reason"] == "claim_high_risk"
    assert fake_bitrix.tasks == {}
    assert seeded_db.scalars(select(OutboundMessage)).all() == []
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "manual_review_created"))
    assert audit is not None

    # Повтор не создаёт дубль manual review.
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 1


def test_escalate_human_claim_uses_department_head(seeded_db: Session, fake_bitrix) -> None:
    department = seeded_db.scalar(select(Department).where(Department.name == "Реализация"))
    head = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    assert department is not None and head is not None
    department.head_employee_id = head.id
    seeded_db.commit()
    case = _make_case(
        seeded_db,
        action=RecommendedAction.escalate_human,
        message_class=MessageClass.claim,
        category_code="realizaciya",
        subcategory_code="schet",
        summary="Претензия по счёту",
        texts=("Это претензия по счёту",),
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.claim_high_risk
    assert review.assigned_to == head.id


def test_escalate_human_non_claim_goes_other(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        action=RecommendedAction.escalate_human,
        message_class=MessageClass.ambiguous,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        texts=("Сделайте как в прошлый раз",),
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.other
    assert review.proposed_payload["reason"] == "escalated_by_classifier"
    assert review.assigned_to is None
    assert fake_bitrix.tasks == {}
    assert seeded_db.scalars(select(OutboundMessage)).all() == []


def test_no_action_closes_case_without_external_calls(seeded_db: Session, fake_bitrix) -> None:
    case = _make_case(
        seeded_db,
        action=RecommendedAction.no_action,
        message_class=MessageClass.informational,
        category_code="prochee",
        subcategory_code="nestandartnye_obrashcheniya",
        required_data=[],
        summary="Благодарность",
        texts=("Спасибо, получили",),
    )
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.closed
    assert case.closed_at is not None
    assert case.result_action == "no_action"
    assert fake_bitrix.tasks == {}
    assert seeded_db.scalars(select(OutboundMessage)).all() == []
    audit = seeded_db.scalar(select(AuditLog).where(AuditLog.action == "case_closed_informational"))
    assert audit is not None


def test_automation_disabled_blocks_dispatch_but_manual_force_works(
    seeded_db: Session, fake_bitrix
) -> None:
    company = seeded_db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    company.automation_enabled = False
    seeded_db.commit()
    case = _make_case(seeded_db, missing_data=[])
    dispatch_case(seeded_db, case.id)
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.proposed_payload["reason"] == "automation_disabled"
    assert review.proposed_payload["scope"] == "company"
    assert fake_bitrix.tasks == {}

    # Ручное подтверждение (force_action) игнорирует выключенную автоматизацию.
    dispatch_case(seeded_db, case.id, force_action="create_task")
    seeded_db.commit()
    seeded_db.refresh(case)
    assert case.status == CaseStatus.transferred_to_crm
    assert case.bitrix_task_id is not None
    assert len(fake_bitrix.tasks) == 1


def test_transient_bitrix_error_retries_then_creates_one_task(
    seeded_db: Session, fake_bitrix, monkeypatch
) -> None:
    case = _make_case(seeded_db, missing_data=[])
    fake_bitrix.add_task_error = BitrixTransientError("HTTP 503", status_code=503)
    outbox = _dispatch_outbox(seeded_db, case)

    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert "503" in (outbox.last_error or "")
    assert case.status == CaseStatus.classified
    assert case.bitrix_task_id is None
    assert seeded_db.scalars(
        select(AuditLog).where(AuditLog.action == "outbox_retry_scheduled")
    ).all()

    fake_bitrix.add_task_error = None
    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.sent
    assert outbox.attempts == 2
    assert case.status == CaseStatus.transferred_to_crm
    assert case.bitrix_task_id is not None
    assert len(fake_bitrix.tasks) == 1


def test_permanent_bitrix_error_dead_creates_integration_review(
    seeded_db: Session, fake_bitrix
) -> None:
    case = _make_case(seeded_db, missing_data=[])
    fake_bitrix.add_task_error = BitrixPermanentError(
        "USER_NOT_FOUND", code="USER_NOT_FOUND", status_code=400
    )
    outbox = _dispatch_outbox(seeded_db, case)
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 1
    assert case.status == CaseStatus.error_manual_review
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error
    assert reviews[0].case_id == case.id
    assert seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbox_dead")) is not None


def test_max_attempts_transient_error_goes_dead_with_single_review(
    seeded_db: Session, fake_bitrix
) -> None:
    case = _make_case(seeded_db, missing_data=[])
    fake_bitrix.add_task_error = BitrixTransientError("timeout")
    outbox = _dispatch_outbox(seeded_db, case)
    outbox.max_attempts = 2
    seeded_db.commit()
    for _ in range(2):
        outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        seeded_db.commit()
        assert claim_pending(seeded_db, 10) == [outbox.id]
        process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 2
    assert case.status == CaseStatus.error_manual_review
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error


def test_retry_after_task_created_but_tx_failed_reuses_task(
    seeded_db: Session, fake_bitrix, monkeypatch
) -> None:
    case = _make_case(seeded_db, missing_data=[])
    outbox = _dispatch_outbox(seeded_db, case)
    original_render = dispatch_module.render_template
    state = {"failed": False}

    def flaky_render(db, code, values=None):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("temporary failure after task add")
        return original_render(db, code, values)

    monkeypatch.setattr(dispatch_module, "render_template", flaky_render)
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.pending
    # Задача уже создана в моке, но транзакция БД откатилась.
    assert len(fake_bitrix.tasks) == 1
    assert case.bitrix_task_id is None
    assert case.status == CaseStatus.classified

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.sent
    assert len(fake_bitrix.tasks) == 1
    assert case.bitrix_task_id == next(iter(fake_bitrix.tasks))
    assert len(seeded_db.scalars(select(OutboundMessage)).all()) == 1


def test_missing_outbound_template_retries_then_dead_with_audit(
    seeded_db: Session, fake_bitrix
) -> None:
    from app.models import MessageTemplate

    template = seeded_db.scalar(
        select(MessageTemplate).where(MessageTemplate.code == "confirmation_task_registered")
    )
    assert template is not None
    template.is_active = False
    seeded_db.commit()
    case = _make_case(seeded_db, missing_data=[])
    outbox = _dispatch_outbox(seeded_db, case)
    outbox.max_attempts = 2
    seeded_db.commit()

    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert "Шаблон" in (outbox.last_error or "")
    assert case.bitrix_task_id is None
    assert case.status == CaseStatus.classified
    assert len(fake_bitrix.tasks) == 1
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbound_template_missing"))
        is not None
    )

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    assert claim_pending(seeded_db, 10) == [outbox.id]
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    seeded_db.refresh(case)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 2
    assert case.status == CaseStatus.error_manual_review
    # Задача, созданная до сбоя, переиспользована по UF_AI_CASE_ID, дубля нет.
    assert len(fake_bitrix.tasks) == 1
    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    assert reviews[0].reason == ManualReviewReason.integration_error


# ===== BitrixClient: маппинг ошибок =====


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def test_bitrix_client_maps_transient_and_permanent_errors(monkeypatch) -> None:
    client = BitrixClient(base_url="http://bitrix.test", token="token", timeout=1)

    def ok_post(url, params, json, timeout):
        assert url == "http://bitrix.test/rest/tasks.task.add"
        assert params == {"auth": "token"}
        assert timeout == 1
        return _FakeHttpResponse(200, {"result": {"task": {"id": 1000}}})

    monkeypatch.setattr("app.services.bitrix_client.httpx.post", ok_post)
    task = client.add_task({"TITLE": "x"})
    assert task["id"] == 1000

    def make_post(status: int, payload: Any):
        def _post(url, params, json, timeout):
            return _FakeHttpResponse(status, payload)

        return _post

    for status in (429, 500, 503):
        monkeypatch.setattr(
            "app.services.bitrix_client.httpx.post",
            make_post(status, {"error": "INJECTED", "error_description": "fault"}),
        )
        with pytest.raises(BitrixTransientError):
            client.add_task({"TITLE": "x"})

    for status, code in (
        (400, "USER_NOT_FOUND"),
        (401, "INVALID_TOKEN"),
        (403, "DENIED"),
        (404, "TASK_NOT_FOUND"),
    ):
        monkeypatch.setattr(
            "app.services.bitrix_client.httpx.post",
            make_post(status, {"error": code, "error_description": "bad"}),
        )
        with pytest.raises(BitrixPermanentError) as exc_info:
            client.add_task({"TITLE": "x"})
        assert exc_info.value.code == code

    # Bitrix-ошибка даже при HTTP 200 трактуется как постоянная.
    monkeypatch.setattr(
        "app.services.bitrix_client.httpx.post",
        make_post(200, {"error": "USER_NOT_FOUND", "error_description": "no user"}),
    )
    with pytest.raises(BitrixPermanentError):
        client.add_task({"TITLE": "x"})

    def timeout_post(url, params, json, timeout):
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr("app.services.bitrix_client.httpx.post", timeout_post)
    with pytest.raises(BitrixTransientError):
        client.add_task({"TITLE": "x"})


def test_bitrix_client_methods_payloads(monkeypatch) -> None:
    client = BitrixClient(base_url="http://bitrix.test", token="token", timeout=1)
    calls: list[tuple[str, dict]] = []

    def fake_post(url, params, json, timeout):
        method = url.rsplit("/", 1)[-1]
        calls.append((method, json))
        if method == "tasks.task.list":
            return _FakeHttpResponse(200, {"result": {"tasks": [{"id": 1}]}})
        if method == "task.commentitem.add":
            return _FakeHttpResponse(200, {"result": 5})
        if method == "task.commentitem.getlist":
            return _FakeHttpResponse(200, {"result": [{"id": 5}]})
        if method == "user.get":
            return _FakeHttpResponse(200, {"result": {"id": 101}})
        if method in {"tasks.task.get", "tasks.task.update"}:
            return _FakeHttpResponse(200, {"result": {"task": {"id": 1000}}})
        return _FakeHttpResponse(200, {"result": []})

    monkeypatch.setattr("app.services.bitrix_client.httpx.post", fake_post)
    assert client.list_tasks({"UF_AI_CASE_ID": "x"}, limit=10, offset=2) == [{"id": 1}]
    assert client.add_comment(1000, 900, "text") == 5
    assert client.get_comments(1000) == [{"id": 5}]
    assert client.get_user(101) == {"id": 101}
    assert client.get_task(1000)["id"] == 1000
    assert client.update_task(1000, {"TITLE": "new"})["id"] == 1000
    payloads = dict(calls)
    assert payloads["tasks.task.list"] == {
        "filter": {"UF_AI_CASE_ID": "x"},
        "limit": 10,
        "offset": 2,
    }
    assert payloads["task.commentitem.add"] == {
        "TASKID": 1000,
        "FIELDS": {"POST_MESSAGE": "text", "AUTHOR_ID": 900},
    }
    assert payloads["tasks.task.update"]["id"] == 1000
    assert payloads["user.get"] == {"ID": 101}
