"""Классификация входящего сообщения: вызов LLM, валидация, repair, создание case."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    AiRun,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    InboundMessage,
    ManualReviewItem,
    RawEvent,
    Subcategory,
    SystemSetting,
)
from app.models.enums import (
    AutomationMode,
    CaseStatus,
    EventStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    RecommendedAction,
    Urgency,
)
from app.services.audit import record_audit
from app.services.classifier.context import build_context
from app.services.classifier.llm import ClassifierLLM, LLMResponse, get_classifier_llm
from app.services.classifier.masking import mask_payload
from app.services.classifier.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from app.services.classifier.validator import ValidationResult, validate_classification

logger = logging.getLogger("app.classifier")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _setting_value(db: Session, key: str, default: Any) -> Any:
    item = db.get(SystemSetting, key)
    if item is None:
        return default
    return item.value


def _automation_mode(db: Session) -> AutomationMode:
    value = _setting_value(db, "default_automation_mode", AutomationMode.test.value)
    try:
        return AutomationMode(str(value).strip().lower())
    except ValueError:
        logger.warning("Некорректный default_automation_mode=%r, использую test", value)
        return AutomationMode.test


def _float_setting(db: Session, key: str, default: float) -> float:
    value = _setting_value(db, key, default)
    try:
        if isinstance(value, bool):
            raise ValueError
        return float(value)
    except (TypeError, ValueError):
        return default


def _log_ai_run(
    db: Session,
    *,
    message: InboundMessage,
    llm: ClassifierLLM,
    response: LLMResponse,
    request_payload_masked: dict[str, Any],
    validation: ValidationResult,
) -> AiRun:
    run = AiRun(
        raw_event_id=message.raw_event_id,
        case_id=None,
        provider=llm.provider,
        model=llm.model,
        prompt_version=PROMPT_VERSION,
        request_payload_masked=request_payload_masked,
        response_raw=response.raw if response.raw is not None else {"text": response.text},
        parsed_output=validation.parsed,
        is_valid=validation.valid,
        validation_errors=validation.errors,
        confidence=validation.confidence,
        latency_ms=response.latency_ms,
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
    )
    db.add(run)
    db.flush()
    return run


def _link_case(
    db: Session,
    *,
    case: Case,
    message: InboundMessage,
    runs: list[AiRun],
) -> None:
    for run in runs:
        run.case_id = case.id
    existing_link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == message.id))
    if existing_link is None:
        db.add(CaseMessage(case_id=case.id, message_id=message.id))
    message.case_id = case.id
    db.flush()


def _manual_review_proposal(
    data: dict[str, Any],
    mode: AutomationMode,
    confidence_band: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mode": mode.value,
        "message_class": data["message_class"],
        "category": data["category"],
        "subcategory": data["subcategory"],
        "confidence": data["confidence"],
        "recommended_action": data["recommended_action"],
        "reason": data["reason"],
    }
    if confidence_band is not None:
        payload["confidence_band"] = confidence_band
    return payload


def _set_raw_event_status(
    db: Session,
    raw_event_id: uuid.UUID,
    *,
    status: EventStatus,
    now: datetime,
) -> None:
    raw_event = db.get(RawEvent, raw_event_id)
    if raw_event is None:
        return
    raw_event.status = status
    if status == EventStatus.processed:
        raw_event.processed_at = raw_event.processed_at or now
    elif status == EventStatus.manual_review:
        raw_event.processed_at = now


def _handle_invalid_output(
    db: Session,
    *,
    message: InboundMessage,
    chat: Chat,
    company: Company,
    runs: list[AiRun],
    validation: ValidationResult,
    last_raw_text: str,
) -> None:
    now = _utcnow()
    ai_output: dict[str, Any] = (
        validation.parsed if validation.parsed is not None else {"raw_output": last_raw_text}
    )
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.error_manual_review,
        required_data=[],
        missing_data=[],
        ai_output=ai_output,
        classifier_version=PROMPT_VERSION,
        first_message_at=message.sent_at or now,
        grouping_key=None,
    )
    db.add(case)
    db.flush()
    _link_case(db, case=case, message=message, runs=runs)
    existing_review = db.scalar(
        select(ManualReviewItem).where(
            ManualReviewItem.case_id == case.id,
            ManualReviewItem.reason == ManualReviewReason.invalid_ai_output,
        )
    )
    if existing_review is None:
        db.add(
            ManualReviewItem(
                case_id=case.id,
                raw_event_id=message.raw_event_id,
                reason=ManualReviewReason.invalid_ai_output,
                status=ManualReviewStatus.open,
                proposed_payload={
                    "errors": validation.errors,
                    "raw_output": last_raw_text,
                },
            )
        )
    _set_raw_event_status(db, message.raw_event_id, status=EventStatus.manual_review, now=now)
    record_audit(
        db,
        "classification_invalid",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "raw_event_id": str(message.raw_event_id),
            "errors": validation.errors,
            "attempts": len(runs),
        },
    )
    record_audit(
        db,
        "manual_review_created",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "reason": ManualReviewReason.invalid_ai_output.value,
            "raw_event_id": str(message.raw_event_id),
        },
    )
    db.flush()


def _handle_valid_output(
    db: Session,
    *,
    message: InboundMessage,
    chat: Chat,
    company: Company,
    runs: list[AiRun],
    data: dict[str, Any],
) -> None:
    now = _utcnow()
    category = db.scalar(select(Category).where(Category.code == data["category"]))
    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id,
            Subcategory.code == data["subcategory"],
        )
    )
    related_case_id = uuid.UUID(data["related_case_id"]) if data.get("related_case_id") else None
    mode = _automation_mode(db)
    auto_threshold = _float_setting(
        db, "confidence_auto_threshold", settings.CONFIDENCE_AUTO_THRESHOLD
    )
    manual_threshold = _float_setting(
        db, "confidence_manual_threshold", settings.CONFIDENCE_MANUAL_THRESHOLD
    )
    confidence = float(data["confidence"])

    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.classified,
        message_class=MessageClass(data["message_class"]),
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary=data["summary"],
        required_data=list(data["required_data"]),
        missing_data=list(data["missing_data"]),
        urgency=Urgency(data["urgency"]),
        confidence=confidence,
        recommended_action=RecommendedAction(data["recommended_action"]),
        reason=data["reason"],
        related_case_id=related_case_id,
        ai_output=data,
        classifier_version=PROMPT_VERSION,
        classified_at=now,
        first_message_at=message.sent_at or now,
        grouping_key=None,
    )
    db.add(case)
    db.flush()
    _link_case(db, case=case, message=message, runs=runs)

    manual_reason: ManualReviewReason | None = None
    confidence_band: str | None = None
    if mode == AutomationMode.test:
        case.status = CaseStatus.classified
        record_audit(
            db,
            "classification_shadow",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "mode": mode.value,
                "message_class": data["message_class"],
                "category": data["category"],
                "subcategory": data["subcategory"],
                "confidence": confidence,
                "recommended_action": data["recommended_action"],
            },
        )
    elif mode == AutomationMode.manual:
        case.status = CaseStatus.error_manual_review
        manual_reason = ManualReviewReason.other
    else:  # auto
        if confidence >= auto_threshold:
            case.status = CaseStatus.classified
        else:
            case.status = CaseStatus.error_manual_review
            manual_reason = ManualReviewReason.low_confidence
            confidence_band = "medium" if confidence >= manual_threshold else "low"

    record_audit(
        db,
        "case_classified",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "mode": mode.value,
            "company_id": str(company.id),
            "chat_id": str(chat.id),
            "message_class": data["message_class"],
            "category": data["category"],
            "subcategory": data["subcategory"],
            "confidence": confidence,
            "recommended_action": data["recommended_action"],
            "case_status": case.status.value,
        },
    )

    if manual_reason is not None:
        db.add(
            ManualReviewItem(
                case_id=case.id,
                raw_event_id=message.raw_event_id,
                reason=manual_reason,
                status=ManualReviewStatus.open,
                proposed_payload=_manual_review_proposal(data, mode, confidence_band),
            )
        )
        _set_raw_event_status(db, message.raw_event_id, status=EventStatus.manual_review, now=now)
        record_audit(
            db,
            "manual_review_created",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "reason": manual_reason.value,
                "confidence_band": confidence_band,
                "raw_event_id": str(message.raw_event_id),
            },
        )
    else:
        _set_raw_event_status(db, message.raw_event_id, status=EventStatus.processed, now=now)
    db.flush()
    logger.info(
        "Сообщение %s классифицировано: case=%s mode=%s status=%s class=%s category=%s/%s "
        "confidence=%.2f",
        message.id,
        case.id,
        mode.value,
        case.status.value,
        data["message_class"],
        data["category"],
        data["subcategory"],
        confidence,
    )


def classify_inbound_message(
    db: Session,
    inbound_message_id: uuid.UUID | str,
    llm: ClassifierLLM | None = None,
) -> None:
    """Классифицировать входящее сообщение (без commit — коммитит outbox)."""
    message_uuid = (
        inbound_message_id
        if isinstance(inbound_message_id, uuid.UUID)
        else uuid.UUID(str(inbound_message_id))
    )
    message = db.get(InboundMessage, message_uuid)
    if message is None:
        logger.warning("inbound_message %s не найден", message_uuid)
        return
    if message.case_id is not None:
        logger.info("Сообщение %s уже привязано к case, пропускаю", message.id)
        return
    existing_link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == message.id))
    if existing_link is not None:
        logger.info("Сообщение %s уже есть в case_messages, пропускаю", message.id)
        return

    chat = db.scalar(
        select(Chat).where(
            Chat.channel == message.channel,
            Chat.external_chat_id == message.external_chat_id,
        )
    )
    if chat is None:
        raise RuntimeError(f"Чат для сообщения {message.id} не найден")
    company = db.get(Company, chat.company_id)
    if company is None:
        raise RuntimeError(f"Компания для чата {chat.id} не найдена")

    context = build_context(db, message, chat, company)
    masked_context = mask_payload(context)
    adapter = llm or get_classifier_llm(settings)
    base_payload: dict[str, Any] = {
        "system": SYSTEM_PROMPT,
        "context": masked_context,
    }
    request_payload: dict[str, Any] = {"context": masked_context}

    response = adapter.classify(base_payload)
    validation = validate_classification(response.text, db, company)
    runs = [
        _log_ai_run(
            db,
            message=message,
            llm=adapter,
            response=response,
            request_payload_masked=request_payload,
            validation=validation,
        )
    ]
    last_raw_text = response.text

    if not validation.valid:
        logger.info(
            "Первый ответ LLM для сообщения %s невалиден, запускаю repair: %s",
            message.id,
            validation.errors,
        )
        repair_payload = {
            "system": SYSTEM_PROMPT,
            "context": masked_context,
            "validation_errors": validation.errors,
        }
        repair_request_payload = {
            "context": masked_context,
            "validation_errors": list(validation.errors),
        }
        repair_response = adapter.classify(repair_payload)
        repair_validation = validate_classification(repair_response.text, db, company)
        runs.append(
            _log_ai_run(
                db,
                message=message,
                llm=adapter,
                response=repair_response,
                request_payload_masked=repair_request_payload,
                validation=repair_validation,
            )
        )
        validation = repair_validation
        last_raw_text = repair_response.text

    if not validation.valid or validation.normalized is None:
        _handle_invalid_output(
            db,
            message=message,
            chat=chat,
            company=company,
            runs=runs,
            validation=validation,
            last_raw_text=last_raw_text,
        )
        return

    _handle_valid_output(
        db,
        message=message,
        chat=chat,
        company=company,
        runs=runs,
        data=validation.normalized,
    )
