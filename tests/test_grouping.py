"""Тесты группировки сообщений, flush пакета и ответов на уточнения."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.classifier.service as classifier_service_module
import app.services.dispatch as dispatch_module
from app.models import (
    AiRun,
    AuditLog,
    Case,
    CaseMessage,
    Chat,
    Company,
    InboundMessage,
    ManualReviewItem,
    OutboundMessage,
    OutboxMessage,
    RawEvent,
    SystemSetting,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    ManualReviewReason,
    MessageClass,
    OutboxStatus,
    RecommendedAction,
)
from app.services.classifier.llm import (
    ClassifierLLM,
    LLMResponse,
    LLMTransientError,
    StubLLM,
)
from app.services.grouping import (
    flush_chat_group,
    get_grouping_window_seconds,
)
from app.services.ingestion import process_raw_event
from app.services.outbox import process_outbox_item


def _company(db: Session) -> Company:
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    return company


def _chat(db: Session, channel: str = "telegram", chat_id: str = "tg-demo-001") -> Chat:
    chat = db.scalar(
        select(Chat).where(Chat.channel == Channel(channel), Chat.external_chat_id == chat_id)
    )
    assert chat is not None
    return chat


def _set_mode(db: Session, mode: str) -> None:
    setting = db.get(SystemSetting, "default_automation_mode")
    assert setting is not None
    setting.value = mode
    db.commit()


def _set_system_window(db: Session, value: Any) -> None:
    setting = db.get(SystemSetting, "grouping_window_seconds")
    assert setting is not None
    setting.value = value
    db.commit()


def _ingest(
    db: Session,
    text: str,
    *,
    message_id: str | None = None,
    chat_id: str = "tg-demo-001",
    channel: str = "telegram",
    quote: dict[str, Any] | None = None,
) -> InboundMessage:
    message_id = message_id or f"msg-{uuid.uuid4().hex[:10]}"
    payload = {
        "event_id": f"evt-{message_id}",
        "channel": channel,
        "chat_id": chat_id,
        "chat_type": "group",
        "message_id": message_id,
        "author": {"id": "client-1", "name": "Иван"},
        "direction": "inbound",
        "type": "text",
        "text": text,
        "quote": quote,
        "attachments": [],
        "timestamp": datetime.now(UTC).isoformat(),
    }
    raw_event = RawEvent(
        idempotency_key=f"{channel}:{chat_id}:{message_id}",
        channel=Channel(channel),
        external_event_id=payload["event_id"],
        external_chat_id=chat_id,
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


def _pending_flushes(db: Session, chat: Chat) -> list[OutboxMessage]:
    items = db.scalars(
        select(OutboxMessage)
        .where(
            OutboxMessage.topic == "chat.group.flush",
            OutboxMessage.status == OutboxStatus.pending,
        )
        .order_by(OutboxMessage.created_at)
    ).all()
    return [item for item in items if str((item.payload or {}).get("chat_id")) == str(chat.id)]


def _pending_outbox(db: Session, topic: str) -> list[OutboxMessage]:
    return list(
        db.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.topic == topic, OutboxMessage.status == OutboxStatus.pending)
            .order_by(OutboxMessage.created_at)
        ).all()
    )


def _process_outbox(db: Session, outbox: OutboxMessage) -> None:
    outbox.status = OutboxStatus.processing
    outbox.attempts = (outbox.attempts or 0) + 1
    outbox.next_attempt_at = datetime.now(UTC) + timedelta(seconds=300)
    db.commit()
    process_outbox_item(db, outbox.id)
    db.refresh(outbox)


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
        return result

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


class ScriptedLLM(ClassifierLLM):
    provider = "scripted"
    model = "scripted-v1"

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def classify(self, payload: dict[str, Any]) -> LLMResponse:
        self.calls.append(payload)
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        item = self.responses[index]
        if isinstance(item, Exception):
            raise item
        text = item(payload) if callable(item) else str(item)
        return LLMResponse(text=text, raw={"content": text}, input_tokens=10, output_tokens=5)


def test_schedule_grouping_merges_messages_and_caps_max_wait(seeded_db: Session) -> None:
    chat = _chat(seeded_db)
    first = _ingest(seeded_db, "Выставите счёт на оплату")
    outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "chat.group.flush")
    )
    assert outbox is not None
    assert outbox.status == OutboxStatus.pending
    assert outbox.aggregate_type == "chat"
    assert outbox.aggregate_id == chat.id
    assert outbox.idempotency_key == f"chat:{chat.id}:group:{first.id}"
    assert outbox.payload["chat_id"] == str(chat.id)
    assert outbox.payload["company_id"] == str(chat.company_id)
    assert first.processing_status == "pending"
    started = datetime.fromisoformat(outbox.payload["group_started_at"])
    assert started.tzinfo is not None
    assert outbox.next_attempt_at >= started + timedelta(seconds=44)
    assert outbox.next_attempt_at <= started + timedelta(seconds=46)

    second = _ingest(seeded_db, "Сумма 10000, контрагент ООО Ромашка, договор 7")
    flushes = _pending_flushes(seeded_db, chat)
    assert len(flushes) == 1
    assert flushes[0].id == outbox.id
    seeded_db.refresh(outbox)
    now = datetime.now(UTC)
    assert outbox.next_attempt_at <= now + timedelta(seconds=46)
    assert outbox.next_attempt_at >= now + timedelta(seconds=40)
    assert second.processing_status == "pending"

    # Max-wait: не задерживать дольше 2 окон от group_started_at.
    old_start = now - timedelta(seconds=80)
    outbox.payload = {**outbox.payload, "group_started_at": old_start.isoformat()}
    seeded_db.commit()
    _ingest(seeded_db, "Договор 8")
    assert len(_pending_flushes(seeded_db, chat)) == 1
    seeded_db.refresh(outbox)
    assert outbox.next_attempt_at == pytest.approx(
        old_start + timedelta(seconds=90), abs=timedelta(seconds=2)
    )
    assert outbox.idempotency_key == f"chat:{chat.id}:group:{first.id}"


def test_grouping_window_company_settings_priority_and_zero(seeded_db: Session) -> None:
    company = _company(seeded_db)
    _set_system_window(seeded_db, 30)
    assert get_grouping_window_seconds(seeded_db, company) == 30.0

    company.settings = {**(company.settings or {}), "grouping_window_seconds": 5}
    seeded_db.commit()
    assert get_grouping_window_seconds(seeded_db, company) == 5.0

    company.settings = {**(company.settings or {}), "grouping_window_seconds": "bad"}
    seeded_db.commit()
    assert get_grouping_window_seconds(seeded_db, company) == 30.0

    _set_system_window(seeded_db, -10)
    assert get_grouping_window_seconds(seeded_db, company) == 45.0

    _set_system_window(seeded_db, "invalid")
    assert get_grouping_window_seconds(seeded_db, company) == 45.0

    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    assert get_grouping_window_seconds(seeded_db, company) == 0.0
    _ingest(seeded_db, "Выставите счёт на оплату")
    outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "chat.group.flush")
    )
    assert outbox is not None
    assert outbox.next_attempt_at <= datetime.now(UTC) + timedelta(seconds=1)


def test_window_zero_from_system_settings_is_immediate(seeded_db: Session) -> None:
    _set_system_window(seeded_db, 0)
    _ingest(seeded_db, "Выставите счёт на оплату")
    outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "chat.group.flush")
    )
    assert outbox is not None
    assert outbox.next_attempt_at <= datetime.now(UTC) + timedelta(seconds=1)


def test_flush_single_message_creates_one_case(seeded_db: Session) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    message = _ingest(
        seeded_db,
        "Здравствуйте, выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1",
    )
    outbox = _pending_flushes(seeded_db, chat)[0]
    _process_outbox(seeded_db, outbox)
    seeded_db.refresh(outbox)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.sent
    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert case.status == CaseStatus.classified
    assert case.message_class == MessageClass.task
    assert case.missing_data == []
    assert message.processing_status == "classified"
    assert message.case_id == case.id
    assert len(seeded_db.scalars(select(CaseMessage)).all()) == 1
    assert seeded_db.scalars(select(ManualReviewItem)).all() == []


def test_flush_two_sequential_messages_same_request_one_case(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    first = _ingest(seeded_db, "Нужен счёт на оплату")
    second = _ingest(seeded_db, "Сумма 10000, контрагент ООО Ромашка, договор 7")
    flushes = _pending_flushes(seeded_db, chat)
    assert len(flushes) == 1
    _process_outbox(seeded_db, flushes[0])

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert case.status == CaseStatus.classified
    assert case.summary
    assert case.missing_data == []
    seeded_db.refresh(first)
    seeded_db.refresh(second)
    assert first.processing_status == "classified"
    assert second.processing_status == "classified"
    assert first.case_id == case.id
    assert second.case_id == case.id
    links = seeded_db.scalars(select(CaseMessage).where(CaseMessage.case_id == case.id)).all()
    assert len(links) == 2
    dispatch_outboxes = _pending_outbox(seeded_db, "case.dispatch")
    assert len(dispatch_outboxes) == 1
    assert dispatch_outboxes[0].payload["case_id"] == str(case.id)
    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 1
    assert runs[0].request_payload_masked["context"]["bundle_size"] == 2
    assert len(runs[0].request_payload_masked["context"]["current_messages"]) == 2


def test_flush_two_independent_requests_creates_two_cases_and_dispatches(
    seeded_db: Session,
) -> None:
    _set_mode(seeded_db, "auto")
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    _ingest(
        seeded_db,
        "Выставите счёт на оплату, сумма 5000, контрагент ООО Ромашка, договор 1",
    )
    _ingest(
        seeded_db,
        "Отдельно выставите счёт на оплату, сумма 6000, контрагент ООО Ромашка, договор 2",
    )
    flushes = _pending_flushes(seeded_db, chat)
    assert len(flushes) == 1
    _process_outbox(seeded_db, flushes[0])

    cases = seeded_db.scalars(select(Case).order_by(Case.created_at)).all()
    assert len(cases) == 2
    assert all(case.status == CaseStatus.classified for case in cases)
    assert all(case.message_class == MessageClass.task for case in cases)
    links = seeded_db.scalars(select(CaseMessage)).all()
    assert len(links) == 2
    assert {link.case_id for link in links} == {case.id for case in cases}
    dispatch_outboxes = _pending_outbox(seeded_db, "case.dispatch")
    assert len(dispatch_outboxes) == 2
    assert {item.payload["case_id"] for item in dispatch_outboxes} == {
        str(case.id) for case in cases
    }
    assert {item.idempotency_key for item in dispatch_outboxes} == {
        f"case:{case.id}:dispatch" for case in cases
    }
    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 1
    assert runs[0].case_id == cases[0].id


def _awaiting_parent(seeded_db: Session) -> tuple[Case, InboundMessage]:
    _set_mode(seeded_db, "auto")
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 45}
    seeded_db.commit()
    _ingest(seeded_db, "Выставите счёт на оплату")
    flush = _pending_flushes(seeded_db, chat)[0]
    _process_outbox(seeded_db, flush)
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.classified
    dispatch_outboxes = _pending_outbox(seeded_db, "case.dispatch")
    assert len(dispatch_outboxes) == 1
    _process_outbox(seeded_db, dispatch_outboxes[0])
    seeded_db.refresh(case)
    assert case.status == CaseStatus.awaiting_clarification
    first_message = seeded_db.scalar(select(InboundMessage))
    assert first_message is not None
    outbound = seeded_db.scalar(select(OutboundMessage))
    assert outbound is not None
    assert outbound.idempotency_key == f"outbound:{case.id}:clarification"
    assert "сумма, контрагент, основание" in outbound.text
    return case, first_message


def test_awaiting_clarification_short_answer_resolves_parent(
    seeded_db: Session, monkeypatch
) -> None:
    case, _first = _awaiting_parent(seeded_db)
    chat = _chat(seeded_db)
    fake_bitrix = _FakeBitrix()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake_bitrix)

    answer = _ingest(seeded_db, "Сумма 250000, контрагент ООО Ромашка, договор 12")
    # Ответ на уточнение обрабатывается немедленно, несмотря на окно 45 сек.
    flushes = _pending_flushes(seeded_db, chat)
    assert len(flushes) == 1
    assert flushes[0].next_attempt_at <= datetime.now(UTC) + timedelta(seconds=1)
    _process_outbox(seeded_db, flushes[0])

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    seeded_db.refresh(case)
    seeded_db.refresh(answer)
    assert answer.case_id == case.id
    assert answer.processing_status == "classified"
    assert case.status == CaseStatus.classified
    assert case.missing_data == []
    assert case.recommended_action == RecommendedAction.create_task
    links = seeded_db.scalars(select(CaseMessage).where(CaseMessage.case_id == case.id)).all()
    assert len(links) == 2
    dispatch_outboxes = _pending_outbox(seeded_db, "case.dispatch")
    assert len(dispatch_outboxes) == 1
    assert dispatch_outboxes[0].idempotency_key == (f"case:{case.id}:dispatch:clarify:{answer.id}")
    assert dispatch_outboxes[0].payload["force_action"] == "create_task"
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "clarification_resolved"))
        is not None
    )

    _process_outbox(seeded_db, dispatch_outboxes[0])
    seeded_db.refresh(case)
    assert case.status == CaseStatus.transferred_to_crm
    assert case.bitrix_task_id is not None
    assert len(fake_bitrix.tasks) == 1
    assert (
        seeded_db.scalar(
            select(OutboundMessage).where(
                OutboundMessage.idempotency_key == f"outbound:{case.id}:confirmation"
            )
        )
        is not None
    )


def test_awaiting_clarification_partial_answer_sends_repeat(
    seeded_db: Session, monkeypatch
) -> None:
    case, _first = _awaiting_parent(seeded_db)
    chat = _chat(seeded_db)
    fake_bitrix = _FakeBitrix()
    monkeypatch.setattr(dispatch_module, "get_bitrix_client", lambda: fake_bitrix)

    answer = _ingest(seeded_db, "Контрагент ООО Ромашка")
    flushes = _pending_flushes(seeded_db, chat)
    assert len(flushes) == 1
    assert flushes[0].next_attempt_at <= datetime.now(UTC) + timedelta(seconds=1)
    _process_outbox(seeded_db, flushes[0])

    assert len(seeded_db.scalars(select(Case)).all()) == 1
    seeded_db.refresh(case)
    assert case.status == CaseStatus.awaiting_clarification
    assert case.missing_data == ["amount", "basis"]
    assert _pending_outbox(seeded_db, "case.dispatch") == []
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "clarification_still_missing"))
        is not None
    )
    repeat = seeded_db.scalar(
        select(OutboundMessage).where(
            OutboundMessage.idempotency_key == f"outbound:{case.id}:clarification:{answer.id}"
        )
    )
    assert repeat is not None
    assert "сумма, основание" in repeat.text
    assert fake_bitrix.tasks == {}


def test_invalid_bundle_creates_manual_review_and_links_messages(
    seeded_db: Session, monkeypatch
) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    adapter = ScriptedLLM(["not a json", "still invalid"])
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    first = _ingest(seeded_db, "Выставите счёт на оплату")
    second = _ingest(seeded_db, "Сумма 10000, контрагент ООО Ромашка, договор 7")
    flush = _pending_flushes(seeded_db, chat)[0]
    _process_outbox(seeded_db, flush)

    assert len(adapter.calls) == 2
    assert adapter.calls[1]["bundle"] is True
    assert adapter.calls[1]["validation_errors"]
    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 2
    assert all(not run.is_valid for run in runs)

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert case.status == CaseStatus.error_manual_review
    assert case.ai_output == {"raw_output": "still invalid"}
    seeded_db.refresh(first)
    seeded_db.refresh(second)
    assert first.case_id == case.id and second.case_id == case.id
    assert first.processing_status == "manual_review"
    assert second.processing_status == "manual_review"
    assert len(seeded_db.scalars(select(CaseMessage)).all()) == 2
    assert all(run.case_id == case.id for run in runs)
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.invalid_ai_output
    assert review.case_id == case.id
    assert review.proposed_payload["raw_output"] == "still invalid"
    assert review.proposed_payload["errors"]
    assert len(review.proposed_payload["message_ids"]) == 2
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "classification_invalid"))
        is not None
    )


def test_flush_error_returns_messages_to_pending_and_retries(
    seeded_db: Session, monkeypatch
) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    seeded_db.commit()
    stub = StubLLM()

    class FlakyLLM(ClassifierLLM):
        provider = "flaky"
        model = "flaky-v1"

        def __init__(self) -> None:
            self.failed = False

        def classify(self, payload: dict[str, Any]) -> LLMResponse:
            if not self.failed:
                self.failed = True
                raise LLMTransientError("temporary llm failure")
            return stub.classify(payload)

    adapter = FlakyLLM()
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    message = _ingest(
        seeded_db,
        "Здравствуйте, выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1",
    )
    outbox = _pending_flushes(seeded_db, chat)[0]
    _process_outbox(seeded_db, outbox)
    seeded_db.refresh(outbox)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert "temporary llm failure" in (outbox.last_error or "")
    assert message.processing_status == "pending"
    assert seeded_db.scalars(select(Case)).all() == []
    assert seeded_db.scalars(select(AiRun)).all() == []

    _process_outbox(seeded_db, outbox)
    seeded_db.refresh(outbox)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.sent
    assert outbox.attempts == 2
    assert outbox.last_error is None
    assert message.processing_status == "classified"
    assert len(seeded_db.scalars(select(Case)).all()) == 1


def test_flush_chat_group_no_pending_messages_is_noop(seeded_db: Session) -> None:
    chat = _chat(seeded_db)
    flush_chat_group(seeded_db, chat.id)
    seeded_db.commit()
    assert seeded_db.scalars(select(Case)).all() == []
