"""Тесты пакетной классификации: схема, валидация, StubLLM и контекст."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AiRun,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    InboundMessage,
    RawEvent,
    Subcategory,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    MessageClass,
    MessageDirection,
    RecommendedAction,
    Urgency,
)
from app.schemas.classifier import (
    BundleClassificationResult,
    bundle_classification_json_schema,
    classification_json_schema,
)
from app.services.classifier.context import build_bundle_context, build_context_from_text
from app.services.classifier.llm import ClassifierLLM, LLMResponse, StubLLM
from app.services.classifier.service import classify_bundle
from app.services.classifier.validator import validate_bundle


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


def _add_message(
    db: Session,
    chat: Chat,
    text: str,
    *,
    ext_id: str | None = None,
    case_id: uuid.UUID | None = None,
    processing_status: str = "pending",
    sent_at: datetime | None = None,
) -> InboundMessage:
    ext_id = ext_id or f"msg-{uuid.uuid4().hex[:10]}"
    raw_event = RawEvent(
        idempotency_key=f"key-{uuid.uuid4()}",
        channel=chat.channel,
        external_chat_id=chat.external_chat_id,
        external_message_id=ext_id,
        payload={},
        status=EventStatus.processed,
    )
    db.add(raw_event)
    db.flush()
    message = InboundMessage(
        raw_event_id=raw_event.id,
        case_id=case_id,
        channel=chat.channel,
        external_chat_id=chat.external_chat_id,
        external_message_id=ext_id,
        author_name="Иван",
        direction=MessageDirection.inbound,
        message_type="text",
        processing_status=processing_status,
        text=text,
        sent_at=sent_at or datetime.now(UTC),
    )
    db.add(message)
    db.flush()
    return message


def _valid_item(company_id: str, source_ids: list[str], **overrides: Any) -> dict[str, Any]:
    item = {
        "message_class": "task",
        "company_id": company_id,
        "category": "realizaciya",
        "subcategory": "schet",
        "summary": "Клиент просит выставить счёт",
        "required_data": ["amount", "counterparty", "basis"],
        "missing_data": [],
        "urgency": "normal",
        "confidence": 0.93,
        "related_case_id": None,
        "recommended_action": "create_task",
        "reason": "Явная просьба выставить счёт",
        "source_message_ids": source_ids,
    }
    item.update(overrides)
    return item


def _bundle_response(payload: dict[str, Any]) -> str:
    context = payload["context"]
    company_id = context["company"]["id"]
    messages = context["current_messages"]
    source_ids = [message["message_id"] for message in messages]
    return json.dumps(
        {
            "requests": [
                _valid_item(company_id, source_ids),
            ]
        },
        ensure_ascii=False,
    )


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
        return LLMResponse(text=text, raw={"content": text}, input_tokens=11, output_tokens=6)


def test_bundle_schema_and_json_schemas() -> None:
    schema = bundle_classification_json_schema()
    assert schema["required"] == ["requests"]
    item_schema = schema["properties"]["requests"]["items"]
    assert "source_message_ids" in item_schema["required"]
    assert "source_message_ids" in item_schema["properties"]
    assert "source_message_ids" not in classification_json_schema()["properties"]

    with pytest.raises(ValidationError):
        BundleClassificationResult.model_validate({"requests": []})

    base = _valid_item(str(uuid.uuid4()), ["m1"])
    with pytest.raises(ValidationError):
        BundleClassificationResult.model_validate(
            {"requests": [{**base, "source_message_ids": []}]}
        )
    no_source = dict(base)
    no_source.pop("source_message_ids")
    with pytest.raises(ValidationError):
        BundleClassificationResult.model_validate({"requests": [no_source]})
    with pytest.raises(ValidationError):
        BundleClassificationResult.model_validate({"requests": [base], "extra": "forbidden"})
    with pytest.raises(ValidationError):
        BundleClassificationResult.model_validate(
            {"requests": [{**base, "source_message_ids": ["m1", "m1"]}]}
        )
    parsed = BundleClassificationResult.model_validate({"requests": [base]})
    assert parsed.requests[0].source_message_ids == ["m1"]


def test_validate_bundle_coverage_and_business_rules(seeded_db: Session) -> None:
    company = _company(seeded_db)
    first = _valid_item(str(company.id), ["m1"])
    second = _valid_item(str(company.id), ["m2"])
    valid = validate_bundle(
        json.dumps({"requests": [first, second]}, ensure_ascii=False),
        seeded_db,
        company,
        ["m1", "m2"],
    )
    assert valid.valid is True
    assert len(valid.items) == 2
    assert valid.items[0]["source_message_ids"] == ["m1"]
    assert valid.confidence == pytest.approx(0.93)

    missing = validate_bundle(
        json.dumps({"requests": [first]}, ensure_ascii=False),
        seeded_db,
        company,
        ["m1", "m2"],
    )
    assert missing.valid is False
    assert any("missing_source_message_id" in error for error in missing.errors)

    duplicate = validate_bundle(
        json.dumps(
            {"requests": [first, {**second, "source_message_ids": ["m1"]}]}, ensure_ascii=False
        ),
        seeded_db,
        company,
        ["m1", "m2"],
    )
    assert duplicate.valid is False
    assert any("duplicate_source_message_id" in error for error in duplicate.errors)
    assert any("missing_source_message_id" in error for error in duplicate.errors)

    unknown = validate_bundle(
        json.dumps(
            {"requests": [first, {**second, "source_message_ids": ["m2", "m3"]}]},
            ensure_ascii=False,
        ),
        seeded_db,
        company,
        ["m1", "m2"],
    )
    assert unknown.valid is False
    assert any("unknown_source_message_id" in error for error in unknown.errors)

    bad_item = validate_bundle(
        json.dumps(
            {"requests": [_valid_item(str(company.id), ["m1"], category="unknown"), second]},
            ensure_ascii=False,
        ),
        seeded_db,
        company,
        ["m1", "m2"],
    )
    assert bad_item.valid is False
    assert any("requests[0].unknown_category" in error for error in bad_item.errors)

    # Одиночный формат допустим для одного сообщения и недопустим для пакета.
    single_ok = validate_bundle(json.dumps(first), seeded_db, company, ["m1"])
    assert single_ok.valid is True
    assert single_ok.items[0]["source_message_ids"] == ["m1"]
    single_without_ids = dict(first)
    single_without_ids.pop("source_message_ids")
    single_ok = validate_bundle(json.dumps(single_without_ids), seeded_db, company, ["m1"])
    assert single_ok.valid is True
    single_rejected = validate_bundle(
        json.dumps(single_without_ids), seeded_db, company, ["m1", "m2"]
    )
    assert single_rejected.valid is False
    assert any("bundle_required" in error for error in single_rejected.errors)

    single_bundle_wrapper = validate_bundle(
        json.dumps({"requests": [_valid_item(str(company.id), ["m1"])]}),
        seeded_db,
        company,
        ["m1"],
    )
    assert single_bundle_wrapper.valid is True


def test_stub_bundle_merges_continuation_and_splits_new_request(seeded_db: Session) -> None:
    company = _company(seeded_db)
    context = build_context_from_text(seeded_db, company, "Нужен счёт на оплату")
    base_message = context["current_message"]
    continuation = [
        {**base_message, "message_id": "m1", "text": "Нужен счёт на оплату"},
        {
            **base_message,
            "message_id": "m2",
            "text": "Сумма 10000, контрагент ООО Ромашка, договор 7",
        },
    ]
    context["current_messages"] = continuation
    context["current_message"] = continuation[0]
    context["bundle_size"] = 2
    response = StubLLM().classify({"context": context, "bundle": True})
    parsed = json.loads(response.text)
    assert len(parsed["requests"]) == 1
    item = parsed["requests"][0]
    assert item["source_message_ids"] == ["m1", "m2"]
    assert item["category"] == "realizaciya"
    assert item["subcategory"] == "schet"
    assert item["missing_data"] == []
    assert item["recommended_action"] == "create_task"

    independent = [
        {
            **base_message,
            "message_id": "m1",
            "text": "Выставите счёт на оплату, сумма 5000, контрагент ООО Ромашка, договор 1",
        },
        {
            **base_message,
            "message_id": "m2",
            "text": "Также нужен акт сверки за квартал",
        },
    ]
    context["current_messages"] = independent
    context["current_message"] = independent[0]
    context["bundle_size"] = 2
    response = StubLLM().classify({"context": context, "bundle": True})
    parsed = json.loads(response.text)
    assert len(parsed["requests"]) == 2
    assert parsed["requests"][0]["source_message_ids"] == ["m1"]
    assert parsed["requests"][1]["source_message_ids"] == ["m2"]
    assert parsed["requests"][1]["subcategory"] == "podgotovka"
    validation = validate_bundle(response.text, seeded_db, company, ["m1", "m2"])
    assert validation.valid is True


def _create_awaiting_case(seeded_db: Session) -> tuple[Case, InboundMessage, Chat]:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    category = seeded_db.scalar(select(Category).where(Category.code == "realizaciya"))
    assert category is not None
    subcategory = seeded_db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "schet"
        )
    )
    assert subcategory is not None
    source = _add_message(
        seeded_db,
        chat,
        "Выставите счёт на оплату",
        ext_id="await-src-1",
        processing_status="classified",
    )
    now = datetime.now(UTC)
    parent = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.awaiting_clarification,
        message_class=MessageClass.task,
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary="Клиент просит выставить счёт",
        required_data=["amount", "counterparty", "basis"],
        missing_data=["amount", "counterparty", "basis"],
        urgency=Urgency.normal,
        confidence=0.93,
        recommended_action=RecommendedAction.clarify_client,
        reason="Не хватает данных",
        classifier_version="classifier_v1",
        first_message_at=now,
        classified_at=now,
    )
    seeded_db.add(parent)
    seeded_db.flush()
    source.case_id = parent.id
    seeded_db.add(CaseMessage(case_id=parent.id, message_id=source.id))
    seeded_db.commit()
    return parent, source, chat


def test_context_awaiting_case_and_stub_response(seeded_db: Session) -> None:
    company = _company(seeded_db)
    parent, _source, chat = _create_awaiting_case(seeded_db)
    answer = _add_message(
        seeded_db,
        chat,
        "Сумма 250000, контрагент ООО Ромашка, договор 12",
        ext_id="await-answer-1",
    )
    seeded_db.commit()
    context = build_bundle_context(seeded_db, [answer], chat, company)
    assert context["awaiting_case"] is not None
    awaiting = context["awaiting_case"]
    assert awaiting["id"] == str(parent.id)
    assert awaiting["category"] == "realizaciya"
    assert awaiting["subcategory"] == "schet"
    assert awaiting["required_data"] == ["amount", "counterparty", "basis"]
    assert awaiting["missing_data"] == ["amount", "counterparty", "basis"]
    assert awaiting["messages"][0]["text"] == "Выставите счёт на оплату"
    assert set(context["available_actions"]) == {item.value for item in RecommendedAction}
    assert set(context["available_statuses"]) == {item.value for item in CaseStatus}
    assert context["current_messages"][0]["message_id"] == "await-answer-1"
    assert context["bundle_size"] == 1

    response = StubLLM().classify({"context": context, "bundle": False})
    data = json.loads(response.text)
    assert data["related_case_id"] == str(parent.id)
    assert data["category"] == "realizaciya"
    assert data["subcategory"] == "schet"
    assert data["required_data"] == ["amount", "counterparty", "basis"]
    assert data["missing_data"] == []
    assert data["message_class"] in {"addition", "clarification"}
    assert data["confidence"] == pytest.approx(0.9)
    assert data["recommended_action"] == "append_to_case"

    seeded_db.delete(answer)
    seeded_db.commit()
    partial = _add_message(seeded_db, chat, "Контрагент ООО Ромашка", ext_id="await-answer-2")
    seeded_db.commit()
    partial_context = build_bundle_context(seeded_db, [partial], chat, company)
    partial_data = json.loads(
        StubLLM().classify({"context": partial_context, "bundle": False}).text
    )
    assert partial_data["related_case_id"] == str(parent.id)
    assert partial_data["missing_data"] == ["amount", "basis"]


def test_context_limits_recent_messages(seeded_db: Session) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    base = datetime.now(UTC) - timedelta(minutes=30)
    for index in range(12):
        _add_message(
            seeded_db,
            chat,
            f"Старое сообщение {index}",
            ext_id=f"old-{index}",
            sent_at=base + timedelta(minutes=index),
        )
    current = _add_message(
        seeded_db,
        chat,
        "Текущее сообщение",
        ext_id="current-1",
        sent_at=datetime.now(UTC),
    )
    seeded_db.commit()
    context = build_bundle_context(seeded_db, [current], chat, company)
    assert len(context["recent_messages"]) == 10
    assert len(context["related_cases"]) <= 10
    assert context["recent_messages"][-1]["text"] == "Старое сообщение 11"


def test_classify_bundle_masking_and_repair(seeded_db: Session) -> None:
    company = _company(seeded_db)
    chat = _chat(seeded_db)
    first = _add_message(
        seeded_db,
        chat,
        "Выставите счёт на оплату, сумма 1000, контрагент ООО Ромашка, договор 1, "
        "банковский счёт 40817810099910004312",
        ext_id="bundle-m1",
    )
    second = _add_message(
        seeded_db,
        chat,
        "Дополнительно договор 5, карта 4111 1111 1111 1111",
        ext_id="bundle-m2",
    )
    seeded_db.commit()
    adapter = ScriptedLLM(["not a json", _bundle_response])
    classify_bundle(seeded_db, [first, second], chat, company, llm=adapter)
    seeded_db.commit()

    assert len(adapter.calls) == 2
    first_context = adapter.calls[0]["context"]
    assert adapter.calls[0]["bundle"] is True
    serialized = json.dumps(first_context, ensure_ascii=False)
    assert "40817810099910004312" not in serialized
    assert "4111 1111 1111 1111" not in serialized
    assert "[MASKED_ACCOUNT]" in serialized
    assert "[MASKED_CARD]" in serialized
    assert first_context["bundle_size"] == 2
    assert adapter.calls[1]["validation_errors"]
    assert "invalid_json" in adapter.calls[1]["validation_errors"][0]

    runs = seeded_db.scalars(select(AiRun).order_by(AiRun.created_at)).all()
    assert len(runs) == 2
    assert runs[0].is_valid is False and runs[1].is_valid is True
    assert "40817810099910004312" not in json.dumps(
        runs[1].request_payload_masked, ensure_ascii=False
    )

    cases = seeded_db.scalars(select(Case)).all()
    assert len(cases) == 1
    case = cases[0]
    assert case.status == CaseStatus.classified
    assert case.ai_output is not None
    assert case.ai_output["source_message_ids"] == ["bundle-m1", "bundle-m2"]
    assert len(seeded_db.scalars(select(CaseMessage)).all()) == 2
    seeded_db.refresh(first)
    seeded_db.refresh(second)
    assert first.case_id == case.id and second.case_id == case.id
    assert first.processing_status == "classified"
    assert second.processing_status == "classified"
    assert all(run.case_id == case.id for run in runs)
