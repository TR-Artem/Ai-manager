"""Тесты пайплайна классификации: stub, режимы, repair, ошибки LLM."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.classifier.service as classifier_service_module
from app.models import (
    AiRun,
    AuditLog,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    InboundMessage,
    ManualReviewItem,
    OutboxMessage,
    RawEvent,
    Subcategory,
    SystemSetting,
)
from app.models.enums import (
    CaseStatus,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    OutboxStatus,
    RecommendedAction,
    Urgency,
)
from app.services.classifier.llm import (
    ClassifierLLM,
    LLMPermanentError,
    LLMResponse,
    LLMTransientError,
)
from app.services.classifier.service import classify_inbound_message
from app.services.ingestion import process_raw_event
from app.services.outbox import claim_pending, process_outbox_item


class SequenceLLM(ClassifierLLM):
    provider = "fake"
    model = "fake-model-v1"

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
        return LLMResponse(
            text=text,
            raw={"content": text},
            input_tokens=12,
            output_tokens=7,
            latency_ms=4,
        )


def _valid_schet_json(payload: dict[str, Any]) -> str:
    company_id = payload["context"]["company"]["id"]
    return json.dumps(
        {
            "message_class": "task",
            "company_id": company_id,
            "category": "realizaciya",
            "subcategory": "schet",
            "summary": "Клиент просит выставить счёт",
            "required_data": ["amount", "counterparty", "basis"],
            "missing_data": ["amount", "counterparty", "basis"],
            "urgency": "normal",
            "confidence": 0.93,
            "related_case_id": None,
            "recommended_action": "clarify_client",
            "reason": "Явная просьба выставить счёт",
        },
        ensure_ascii=False,
    )


def _create_inbound_message(
    db: Session,
    text: str,
    *,
    message_id: str | None = None,
    chat_id: str = "tg-demo-001",
    channel: str = "telegram",
) -> tuple[RawEvent, InboundMessage, OutboxMessage]:
    message_id = message_id or f"msg-{uuid.uuid4().hex[:8]}"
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
        "quote": None,
        "attachments": [],
        "timestamp": "2026-01-01T12:00:00Z",
    }
    raw_event = RawEvent(
        idempotency_key=f"{channel}:{chat_id}:{message_id}",
        channel=channel,
        external_event_id=payload["event_id"],
        external_chat_id=chat_id,
        external_message_id=message_id,
        payload=payload,
        status=EventStatus.received,
    )
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    company.settings = {**(company.settings or {}), "grouping_window_seconds": 0}
    db.add(raw_event)
    db.commit()
    process_raw_event(db, raw_event.id)
    db.commit()
    message = db.scalar(
        select(InboundMessage).where(InboundMessage.external_message_id == message_id)
    )
    assert message is not None
    chat = db.scalar(select(Chat).where(Chat.channel == channel, Chat.external_chat_id == chat_id))
    assert chat is not None
    outbox = db.scalar(
        select(OutboxMessage).where(
            OutboxMessage.topic == "chat.group.flush",
            OutboxMessage.aggregate_id == chat.id,
        )
    )
    assert outbox is not None
    return raw_event, message, outbox


def _run_classification(db: Session, outbox_id: uuid.UUID) -> None:
    claimed = claim_pending(db, 10)
    assert outbox_id in claimed
    process_outbox_item(db, outbox_id)


def _set_mode(db: Session, mode: str) -> None:
    setting = db.get(SystemSetting, "default_automation_mode")
    assert setting is not None
    setting.value = mode
    db.commit()


def test_masked_request_payload_preserves_ids_and_masks_text(seeded_db: Session) -> None:
    raw_event, message, outbox = _create_inbound_message(
        seeded_db,
        "Выставите счёт, сумма 250000, контрагент ООО Ромашка, договор 12, "
        "счёт 40817810099910004312, тел +7 999 123-45-67",
        message_id="msg-3753166851",
    )
    _run_classification(seeded_db, outbox.id)

    run = seeded_db.scalar(select(AiRun))
    assert run is not None
    context = run.request_payload_masked["context"]
    company = seeded_db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    assert context["company"]["id"] == str(company.id)
    assert context["current_message"]["message_id"] == "msg-3753166851"
    assert context["current_messages"][0]["message_id"] == "msg-3753166851"
    assert "[MASKED_ACCOUNT]" in context["current_message"]["text"]
    assert "[MASKED_PHONE]" in context["current_message"]["text"]
    assert "40817810099910004312" not in json.dumps(context, ensure_ascii=False)
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert message.case_id == case.id


def test_stub_success_creates_ai_run_case_and_links(seeded_db: Session) -> None:
    raw_event, message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(message)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.sent
    assert outbox.processed_at is not None
    assert outbox.last_error is None
    assert raw_event.status == EventStatus.processed

    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 1
    run = runs[0]
    assert run.raw_event_id == raw_event.id
    assert run.provider == "stub"
    assert run.model
    assert run.prompt_version == "classifier_v1"
    assert run.request_payload_masked["context"]["current_message"]["text"]
    assert run.response_raw is not None
    assert run.parsed_output is not None
    assert run.is_valid is True
    assert run.validation_errors == []
    assert run.confidence == pytest.approx(0.93, abs=0.02)
    assert run.latency_ms is not None
    assert run.input_tokens is not None
    assert run.output_tokens is not None

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert run.case_id == case.id
    assert case.status == CaseStatus.classified
    assert case.message_class == MessageClass.task
    assert case.recommended_action == RecommendedAction.clarify_client
    assert case.urgency == Urgency.normal
    assert case.summary
    assert case.reason
    assert case.confidence == pytest.approx(0.93, abs=0.02)
    assert case.required_data == ["amount", "counterparty", "basis"]
    assert case.missing_data
    assert case.related_case_id is None
    assert case.ai_output is not None
    assert case.classifier_version == "classifier_v1"
    assert case.classified_at is not None
    assert case.first_message_at == message.sent_at
    assert case.grouping_key is None

    category = seeded_db.scalar(select(Category).where(Category.code == "realizaciya"))
    subcategory = seeded_db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "schet"
        )
    )
    company = seeded_db.scalar(select(Company).where(Company.slug == "romashka"))
    chat = seeded_db.scalar(
        select(Chat).where(Chat.channel == "telegram", Chat.external_chat_id == "tg-demo-001")
    )
    assert case.category_id == category.id
    assert case.subcategory_id == subcategory.id
    assert case.company_id == company.id
    assert case.chat_id == chat.id
    assert message.case_id == case.id

    links = seeded_db.scalars(select(CaseMessage)).all()
    assert len(links) == 1
    assert links[0].case_id == case.id
    assert links[0].message_id == message.id

    assert seeded_db.scalars(select(ManualReviewItem)).all() == []
    actions = set(seeded_db.scalars(select(AuditLog.action)).all())
    assert "classification_shadow" in actions
    assert "case_classified" in actions

    # Повторный запуск классификации/обработки не создаёт дублей.
    classify_inbound_message(seeded_db, message.id)
    seeded_db.commit()
    process_outbox_item(seeded_db, outbox.id)
    assert len(seeded_db.scalars(select(AiRun)).all()) == 1
    assert len(seeded_db.scalars(select(Case)).all()) == 1
    assert len(seeded_db.scalars(select(CaseMessage)).all()) == 1
    assert len(seeded_db.scalars(select(OutboxMessage)).all()) == 1


def test_auto_mode_low_confidence_creates_manual_review(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    raw_event, _message, outbox = _create_inbound_message(seeded_db, "Сделайте как в прошлый раз")
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.sent
    assert raw_event.status == EventStatus.manual_review

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    assert case.message_class == MessageClass.ambiguous
    assert case.confidence == pytest.approx(0.45)
    assert case.recommended_action == RecommendedAction.escalate_human

    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.low_confidence
    assert review.status == ManualReviewStatus.open
    assert review.case_id == case.id
    assert review.raw_event_id == raw_event.id
    payload = review.proposed_payload
    assert payload["mode"] == "auto"
    assert payload["confidence_band"] == "low"
    assert payload["message_class"] == "ambiguous"
    assert payload["category"] == "prochee"
    assert payload["subcategory"] == "nestandartnye_obrashcheniya"
    assert payload["confidence"] == pytest.approx(0.45)
    assert payload["recommended_action"] == "escalate_human"
    assert payload["reason"]
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "manual_review_created"))
        is not None
    )


def test_auto_mode_medium_confidence_band(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    raw_event, _message, outbox = _create_inbound_message(
        seeded_db, "Когда будет УПД по последней отгрузке?"
    )
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(raw_event)
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    assert case.message_class == MessageClass.clarification
    assert case.confidence == pytest.approx(0.78)
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.low_confidence
    assert review.proposed_payload["confidence_band"] == "medium"
    assert raw_event.status == EventStatus.manual_review


def test_manual_mode_creates_other_manual_review(seeded_db: Session) -> None:
    _set_mode(seeded_db, "manual")
    raw_event, _message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    assert outbox.status == OutboxStatus.sent
    assert raw_event.status == EventStatus.manual_review
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.other
    assert review.proposed_payload["mode"] == "manual"
    assert review.proposed_payload["message_class"] == "task"
    assert review.proposed_payload["category"] == "realizaciya"
    assert review.proposed_payload["subcategory"] == "schet"
    assert review.proposed_payload["confidence"] == pytest.approx(0.93, abs=0.02)
    assert review.proposed_payload["recommended_action"] == "clarify_client"
    assert review.proposed_payload["reason"]


def test_test_mode_classified_without_manual_review_even_low_confidence(
    seeded_db: Session,
) -> None:
    _set_mode(seeded_db, "test")
    raw_event, _message, outbox = _create_inbound_message(seeded_db, "Сделайте как в прошлый раз")
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(raw_event)
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.classified
    assert case.confidence == pytest.approx(0.45)
    assert seeded_db.scalars(select(ManualReviewItem)).all() == []
    assert raw_event.status == EventStatus.processed
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "classification_shadow"))
        is not None
    )


def test_invalid_output_repaired_once(seeded_db: Session, monkeypatch) -> None:
    adapter = SequenceLLM(["not a json", _valid_schet_json])
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    _raw_event, _message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    _run_classification(seeded_db, outbox.id)

    assert len(adapter.calls) == 2
    second_payload = adapter.calls[1]
    assert second_payload["validation_errors"]
    assert "validation_errors" in second_payload

    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 2
    invalid_runs = [run for run in runs if not run.is_valid]
    valid_runs = [run for run in runs if run.is_valid]
    assert len(invalid_runs) == 1
    assert len(valid_runs) == 1
    assert invalid_runs[0].validation_errors
    assert invalid_runs[0].parsed_output is None
    assert valid_runs[0].confidence == pytest.approx(0.93)
    assert valid_runs[0].case_id is not None

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.classified
    assert seeded_db.scalars(select(ManualReviewItem)).all() == []
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.sent


def test_two_invalid_outputs_create_invalid_ai_output_review(
    seeded_db: Session, monkeypatch
) -> None:
    adapter = SequenceLLM(["not a json", "still invalid"])
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    raw_event, message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    _run_classification(seeded_db, outbox.id)

    assert len(adapter.calls) == 2
    runs = seeded_db.scalars(select(AiRun)).all()
    assert len(runs) == 2
    assert all(not run.is_valid for run in runs)
    assert all(run.validation_errors for run in runs)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.sent
    assert raw_event.status == EventStatus.manual_review

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    assert case.ai_output == {"raw_output": "still invalid"}
    assert case.classifier_version == "classifier_v1"
    assert message.case_id == case.id
    assert len(seeded_db.scalars(select(CaseMessage)).all()) == 1

    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.invalid_ai_output
    assert review.case_id == case.id
    assert review.raw_event_id == raw_event.id
    assert review.proposed_payload["raw_output"] == "still invalid"
    assert review.proposed_payload["errors"]
    assert (
        seeded_db.scalar(select(AuditLog).where(AuditLog.action == "classification_invalid"))
        is not None
    )


def test_transient_llm_error_retries_then_dead_integration_error(
    seeded_db: Session, monkeypatch
) -> None:
    adapter = SequenceLLM([LLMTransientError("timeout")])
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    raw_event, message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    outbox.max_attempts = 2
    seeded_db.commit()

    _run_classification(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.pending
    assert outbox.attempts == 1
    assert "timeout" in (outbox.last_error or "")
    assert seeded_db.scalars(select(Case)).all() == []
    assert seeded_db.scalars(select(AiRun)).all() == []

    outbox.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    seeded_db.commit()
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(raw_event)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 2
    assert "timeout" in (outbox.last_error or "")

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert case.status == CaseStatus.error_manual_review
    assert "счёт" in (case.summary or "")
    assert case.first_message_at == message.sent_at
    assert message.case_id == case.id
    links = seeded_db.scalars(select(CaseMessage)).all()
    assert len(links) == 1
    assert links[0].case_id == case.id
    assert links[0].message_id == message.id

    reviews = seeded_db.scalars(select(ManualReviewItem)).all()
    assert len(reviews) == 1
    review = reviews[0]
    assert review.reason == ManualReviewReason.integration_error
    assert review.case_id == case.id
    assert review.raw_event_id == raw_event.id
    assert seeded_db.scalar(select(AuditLog).where(AuditLog.action == "outbox_dead")) is not None
    assert raw_event.status == EventStatus.processed

    # Повторный вызов для уже обработанного outbox ничего не дублирует.
    process_outbox_item(seeded_db, outbox.id)
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.dead
    assert len(seeded_db.scalars(select(Case)).all()) == 1
    assert len(seeded_db.scalars(select(ManualReviewItem)).all()) == 1


def test_permanent_llm_error_goes_dead_immediately(seeded_db: Session, monkeypatch) -> None:
    adapter = SequenceLLM([LLMPermanentError("invalid api key")])
    monkeypatch.setattr(classifier_service_module, "get_classifier_llm", lambda settings: adapter)
    raw_event, message, outbox = _create_inbound_message(
        seeded_db, "Здравствуйте, выставите счёт на оплату"
    )
    _run_classification(seeded_db, outbox.id)

    seeded_db.refresh(outbox)
    seeded_db.refresh(message)
    assert outbox.status == OutboxStatus.dead
    assert outbox.attempts == 1
    assert "invalid api key" in (outbox.last_error or "")
    assert len(adapter.calls) == 1
    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    assert message.case_id == case.id
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.integration_error
    assert review.case_id == case.id
    assert review.raw_event_id == raw_event.id


def test_auto_mode_high_confidence_creates_dispatch_outbox(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    _raw_event, message, outbox = _create_inbound_message(
        seeded_db,
        "Здравствуйте, выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1",
    )
    _run_classification(seeded_db, outbox.id)

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.classified
    assert case.missing_data == []
    assert case.recommended_action == RecommendedAction.create_task
    seeded_db.refresh(message)
    assert message.processing_status == "classified"
    dispatch_outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch")
    )
    assert dispatch_outbox is not None
    assert dispatch_outbox.status == OutboxStatus.pending
    assert dispatch_outbox.idempotency_key == f"case:{case.id}:dispatch"
    assert dispatch_outbox.payload == {
        "case_id": str(case.id),
        "force_action": None,
        "manual_review_id": None,
    }
    seeded_db.refresh(outbox)
    assert outbox.status == OutboxStatus.sent


def test_auto_mode_claim_dispatches_escalate_human(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    _raw_event, _message, outbox = _create_inbound_message(
        seeded_db, "Почему не выполнена задача? Это уже претензия"
    )
    _run_classification(seeded_db, outbox.id)

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.classified
    assert case.message_class == MessageClass.claim
    assert case.recommended_action == RecommendedAction.escalate_human
    assert case.confidence is not None and case.confidence >= 0.90
    dispatch_outbox = seeded_db.scalar(
        select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch")
    )
    assert dispatch_outbox is not None
    assert dispatch_outbox.payload["force_action"] is None


def test_auto_mode_automation_disabled_creates_manual_review(seeded_db: Session) -> None:
    _set_mode(seeded_db, "auto")
    company = seeded_db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    company.automation_enabled = False
    seeded_db.commit()
    _raw_event, message, outbox = _create_inbound_message(
        seeded_db,
        "Здравствуйте, выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1",
    )
    _run_classification(seeded_db, outbox.id)

    case = seeded_db.scalar(select(Case))
    assert case is not None
    assert case.status == CaseStatus.error_manual_review
    review = seeded_db.scalar(select(ManualReviewItem))
    assert review is not None
    assert review.reason == ManualReviewReason.other
    assert review.proposed_payload["reason"] == "automation_disabled"
    assert review.proposed_payload["scope"] == "company"
    seeded_db.refresh(message)
    assert message.processing_status == "manual_review"
    assert (
        seeded_db.scalar(select(OutboxMessage).where(OutboxMessage.topic == "case.dispatch"))
        is None
    )
