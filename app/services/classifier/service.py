"""Классификация входящих сообщений (одно сообщение и пакет): LLM, валидация, case."""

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
    RawEvent,
    Subcategory,
    SystemSetting,
)
from app.models.enums import (
    AutomationMode,
    CaseStatus,
    EventStatus,
    ManualReviewReason,
    MessageClass,
    RecommendedAction,
    Urgency,
)
from app.services.audit import record_audit
from app.services.classifier.context import build_bundle_context
from app.services.classifier.llm import ClassifierLLM, LLMResponse, get_classifier_llm
from app.services.classifier.masking import mask_context
from app.services.classifier.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from app.services.classifier.validator import (
    BundleValidationResult,
    validate_bundle,
)
from app.services.manual_review import ensure_case_manual_review
from app.services.outbound import enqueue_clarification_outbound
from app.services.outbox import enqueue_outbox
from app.services.routing import automation_disabled_scope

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
    raw_event_id: uuid.UUID | None,
    llm: ClassifierLLM,
    response: LLMResponse,
    request_payload_masked: dict[str, Any],
    validation: BundleValidationResult,
) -> AiRun:
    run = AiRun(
        raw_event_id=raw_event_id,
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


def _link_messages_to_case(db: Session, *, case: Case, messages: list[InboundMessage]) -> None:
    for message in messages:
        existing_link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == message.id))
        if existing_link is None:
            db.add(CaseMessage(case_id=case.id, message_id=message.id))
        message.case_id = case.id
    db.flush()


def _attach_runs_to_case(runs: list[AiRun], case: Case) -> None:
    for run in runs:
        if run.case_id is None:
            run.case_id = case.id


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


def _set_raw_events_status(
    db: Session,
    messages: list[InboundMessage],
    *,
    status: EventStatus,
    now: datetime,
) -> None:
    seen: set[uuid.UUID] = set()
    for message in messages:
        if message.raw_event_id in seen:
            continue
        seen.add(message.raw_event_id)
        raw_event = db.get(RawEvent, message.raw_event_id)
        if raw_event is None:
            continue
        raw_event.status = status
        if status == EventStatus.processed:
            raw_event.processed_at = raw_event.processed_at or now
        elif status == EventStatus.manual_review:
            raw_event.processed_at = now


def _handle_invalid_bundle(
    db: Session,
    *,
    messages: list[InboundMessage],
    chat: Chat,
    company: Company,
    runs: list[AiRun],
    validation: BundleValidationResult,
    last_raw_text: str,
) -> None:
    now = _utcnow()
    first_message = messages[0]
    ai_output: dict[str, Any] = (
        validation.parsed if validation.parsed is not None else {"raw_output": last_raw_text}
    )
    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.error_manual_review,
        required_data=[],
        missing_data=[],
        ai_output=ai_output if isinstance(ai_output, dict) else {"raw_output": last_raw_text},
        classifier_version=PROMPT_VERSION,
        first_message_at=first_message.sent_at or first_message.created_at or now,
        grouping_key=None,
    )
    db.add(case)
    db.flush()
    _link_messages_to_case(db, case=case, messages=messages)
    _attach_runs_to_case(runs, case)
    for message in messages:
        message.processing_status = "manual_review"
    ensure_case_manual_review(
        db,
        case_id=case.id,
        reason=ManualReviewReason.invalid_ai_output,
        proposed_payload={
            "errors": validation.errors,
            "raw_output": last_raw_text,
            "message_ids": [message.external_message_id for message in messages],
        },
        raw_event_id=first_message.raw_event_id,
    )
    _set_raw_events_status(db, messages, status=EventStatus.manual_review, now=now)
    record_audit(
        db,
        "classification_invalid",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "raw_event_id": str(first_message.raw_event_id),
            "message_ids": [message.external_message_id for message in messages],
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
            "raw_event_id": str(first_message.raw_event_id),
        },
    )
    db.flush()
    logger.info(
        "Пакет сообщений %s не прошёл валидацию после repair: case=%s",
        [message.id for message in messages],
        case.id,
    )


def _handle_awaiting_response(
    db: Session,
    *,
    parent: Case,
    chat: Chat,
    company: Company,
    item: dict[str, Any],
    item_messages: list[InboundMessage],
    runs: list[AiRun],
    now: datetime,
) -> None:
    _link_messages_to_case(db, case=parent, messages=item_messages)
    _attach_runs_to_case(runs, parent)
    category = db.scalar(select(Category).where(Category.code == item["category"]))
    subcategory = None
    if category is not None:
        parent.category_id = category.id
        subcategory = db.scalar(
            select(Subcategory).where(
                Subcategory.category_id == category.id,
                Subcategory.code == item["subcategory"],
            )
        )
        if subcategory is not None:
            parent.subcategory_id = subcategory.id
    parent.required_data = list(item["required_data"])
    parent.missing_data = list(item["missing_data"])
    new_summary = item.get("summary")
    if new_summary and new_summary != parent.summary:
        if (
            parent.summary
            and new_summary not in parent.summary
            and parent.summary not in new_summary
        ):
            parent.summary = f"{parent.summary} | {new_summary}"
        else:
            parent.summary = new_summary
    parent.confidence = float(item["confidence"])
    parent.urgency = Urgency(item["urgency"])
    parent.reason = item["reason"]
    parent.ai_output = item
    parent.classified_at = now
    parent.recommended_action = RecommendedAction(item["recommended_action"])
    db.flush()

    first_message_id = str(item_messages[0].id) if item_messages else str(parent.id)
    scope = automation_disabled_scope(
        db,
        company=company,
        chat=chat,
        category=category,
    )
    if scope is not None:
        parent.status = CaseStatus.error_manual_review
        for message in item_messages:
            message.processing_status = "manual_review"
        ensure_case_manual_review(
            db,
            case_id=parent.id,
            reason=ManualReviewReason.other,
            proposed_payload={
                "reason": "automation_disabled",
                "scope": scope,
                "message_class": item["message_class"],
                "category": item["category"],
                "subcategory": item["subcategory"],
                "confidence": item["confidence"],
                "recommended_action": item["recommended_action"],
                "summary": item.get("summary"),
                "classifier_reason": item.get("reason"),
            },
        )
        record_audit(
            db,
            "manual_review_created",
            entity_type="case",
            entity_id=str(parent.id),
            details={
                "reason": ManualReviewReason.other.value,
                "scope": scope,
                "detail": "automation_disabled",
            },
        )
        db.flush()
        return

    if not parent.missing_data:
        parent.status = CaseStatus.classified
        parent.recommended_action = RecommendedAction.create_task
        for message in item_messages:
            message.processing_status = "classified"
        db.flush()
        enqueue_outbox(
            db,
            topic="case.dispatch",
            aggregate_type="case",
            aggregate_id=parent.id,
            idempotency_key=f"case:{parent.id}:dispatch:clarify:{first_message_id}",
            payload={
                "case_id": str(parent.id),
                "force_action": "create_task",
                "manual_review_id": None,
            },
            next_attempt_at=now,
        )
        record_audit(
            db,
            "clarification_resolved",
            entity_type="case",
            entity_id=str(parent.id),
            details={
                "message_id": first_message_id,
                "external_message_ids": [message.external_message_id for message in item_messages],
                "missing_data": [],
            },
        )
        logger.info("Уточнение по кейсу %s закрыто, создан dispatch на создание задачи", parent.id)
        return

    parent.status = CaseStatus.awaiting_clarification
    for message in item_messages:
        message.processing_status = "classified"
    outbound = enqueue_clarification_outbound(
        db,
        case=parent,
        channel=chat.channel,
        external_chat_id=chat.external_chat_id,
        idempotency_key=f"outbound:{parent.id}:clarification:{first_message_id}",
    )
    record_audit(
        db,
        "clarification_still_missing",
        entity_type="case",
        entity_id=str(parent.id),
        details={
            "message_id": first_message_id,
            "external_message_ids": [message.external_message_id for message in item_messages],
            "missing_data": list(parent.missing_data or []),
            "outbound_message_id": str(outbound.id),
        },
    )
    db.flush()
    logger.info(
        "Ответ на уточнение по кейсу %s всё ещё неполный, отправлено повторное уточнение",
        parent.id,
    )


def _handle_new_case_item(
    db: Session,
    *,
    chat: Chat,
    company: Company,
    item: dict[str, Any],
    item_messages: list[InboundMessage],
    runs: list[AiRun],
    now: datetime,
) -> Case:
    first_message = item_messages[0]
    category = db.scalar(select(Category).where(Category.code == item["category"]))
    subcategory = db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id,
            Subcategory.code == item["subcategory"],
        )
    )
    related_case_id = uuid.UUID(item["related_case_id"]) if item.get("related_case_id") else None
    mode = _automation_mode(db)
    auto_threshold = _float_setting(
        db, "confidence_auto_threshold", settings.CONFIDENCE_AUTO_THRESHOLD
    )
    manual_threshold = _float_setting(
        db, "confidence_manual_threshold", settings.CONFIDENCE_MANUAL_THRESHOLD
    )
    confidence = float(item["confidence"])
    scope = automation_disabled_scope(db, company=company, chat=chat, category=category)

    case = Case(
        company_id=company.id,
        chat_id=chat.id,
        status=CaseStatus.classified,
        message_class=MessageClass(item["message_class"]),
        category_id=category.id,
        subcategory_id=subcategory.id,
        summary=item["summary"],
        required_data=list(item["required_data"]),
        missing_data=list(item["missing_data"]),
        urgency=Urgency(item["urgency"]),
        confidence=confidence,
        recommended_action=RecommendedAction(item["recommended_action"]),
        reason=item["reason"],
        related_case_id=related_case_id,
        ai_output=item,
        classifier_version=PROMPT_VERSION,
        classified_at=now,
        first_message_at=first_message.sent_at or first_message.created_at or now,
        grouping_key=None,
    )
    db.add(case)
    db.flush()
    _link_messages_to_case(db, case=case, messages=item_messages)
    _attach_runs_to_case(runs, case)

    manual_reason: ManualReviewReason | None = None
    confidence_band: str | None = None
    manual_extra: dict[str, Any] | None = None
    dispatch_created = False
    if mode == AutomationMode.test:
        case.status = CaseStatus.classified
        record_audit(
            db,
            "classification_shadow",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "mode": mode.value,
                "message_class": item["message_class"],
                "category": item["category"],
                "subcategory": item["subcategory"],
                "confidence": confidence,
                "recommended_action": item["recommended_action"],
            },
        )
    elif mode == AutomationMode.manual:
        case.status = CaseStatus.error_manual_review
        manual_reason = ManualReviewReason.other
        if scope is not None:
            manual_extra = {"reason": "automation_disabled", "scope": scope}
    else:  # auto
        if scope is not None:
            case.status = CaseStatus.error_manual_review
            manual_reason = ManualReviewReason.other
            manual_extra = {"reason": "automation_disabled", "scope": scope}
        elif confidence >= auto_threshold:
            case.status = CaseStatus.classified
            enqueue_outbox(
                db,
                topic="case.dispatch",
                aggregate_type="case",
                aggregate_id=case.id,
                idempotency_key=f"case:{case.id}:dispatch",
                payload={
                    "case_id": str(case.id),
                    "force_action": None,
                    "manual_review_id": None,
                },
                next_attempt_at=now,
            )
            dispatch_created = True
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
            "message_class": item["message_class"],
            "category": item["category"],
            "subcategory": item["subcategory"],
            "confidence": confidence,
            "recommended_action": item["recommended_action"],
            "case_status": case.status.value,
            "dispatch_created": dispatch_created,
            "source_message_ids": item.get("source_message_ids", []),
        },
    )

    if manual_reason is not None:
        proposal = _manual_review_proposal(item, mode, confidence_band)
        if manual_extra is not None:
            proposal["classifier_reason"] = proposal.get("reason")
            proposal.update(manual_extra)
        ensure_case_manual_review(
            db,
            case_id=case.id,
            reason=manual_reason,
            proposed_payload=proposal,
            raw_event_id=first_message.raw_event_id,
        )
        for message in item_messages:
            message.processing_status = "manual_review"
        _set_raw_events_status(db, item_messages, status=EventStatus.manual_review, now=now)
        record_audit(
            db,
            "manual_review_created",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "reason": manual_reason.value,
                "confidence_band": confidence_band,
                "raw_event_id": str(first_message.raw_event_id),
                "scope": scope,
            },
        )
    else:
        for message in item_messages:
            message.processing_status = "classified"
        _set_raw_events_status(db, item_messages, status=EventStatus.processed, now=now)

    db.flush()
    logger.info(
        "Сообщения %s классифицированы: case=%s mode=%s status=%s class=%s category=%s/%s "
        "confidence=%.2f+dispatch=%s",
        [message.id for message in item_messages],
        case.id,
        mode.value,
        case.status.value,
        item["message_class"],
        item["category"],
        item["subcategory"],
        confidence,
        dispatch_created,
    )
    return case


def classify_bundle(
    db: Session,
    messages: list[InboundMessage],
    chat: Chat,
    company: Company,
    llm: ClassifierLLM | None = None,
) -> None:
    """Классифицировать пакет сообщений одного чата (без commit — коммитит outbox)."""
    if not messages:
        return
    first_message = messages[0]
    expected_ids = [message.external_message_id for message in messages]
    bundle_mode = len(messages) > 1
    context = build_bundle_context(db, messages, chat, company)
    masked_context = mask_context(context)
    adapter = llm or get_classifier_llm(settings)
    base_payload: dict[str, Any] = {
        "system": SYSTEM_PROMPT,
        "context": masked_context,
        "bundle": bundle_mode,
    }
    request_payload: dict[str, Any] = {"context": masked_context}

    response = adapter.classify(base_payload)
    validation = validate_bundle(response.text, db, company, expected_ids)
    runs = [
        _log_ai_run(
            db,
            raw_event_id=first_message.raw_event_id,
            llm=adapter,
            response=response,
            request_payload_masked=request_payload,
            validation=validation,
        )
    ]
    last_raw_text = response.text

    if not validation.valid:
        logger.info(
            "Первый ответ LLM для пакета %s невалиден, запускаю repair: %s",
            expected_ids,
            validation.errors,
        )
        repair_payload = {
            "system": SYSTEM_PROMPT,
            "context": masked_context,
            "validation_errors": validation.errors,
            "bundle": bundle_mode,
        }
        repair_request_payload = {
            "context": masked_context,
            "validation_errors": list(validation.errors),
        }
        repair_response = adapter.classify(repair_payload)
        repair_validation = validate_bundle(repair_response.text, db, company, expected_ids)
        runs.append(
            _log_ai_run(
                db,
                raw_event_id=first_message.raw_event_id,
                llm=adapter,
                response=repair_response,
                request_payload_masked=repair_request_payload,
                validation=repair_validation,
            )
        )
        validation = repair_validation
        last_raw_text = repair_response.text

    if not validation.valid or not validation.items:
        _handle_invalid_bundle(
            db,
            messages=messages,
            chat=chat,
            company=company,
            runs=runs,
            validation=validation,
            last_raw_text=last_raw_text,
        )
        return

    now = _utcnow()
    message_by_external_id = {message.external_message_id: message for message in messages}
    for item in validation.items:
        source_ids = list(item.get("source_message_ids") or [])
        source_set = set(source_ids)
        item_messages = [
            message for message in messages if message.external_message_id in source_set
        ]
        if not item_messages:
            item_messages = [
                message_by_external_id[sid] for sid in source_ids if sid in message_by_external_id
            ]
        if not item_messages:
            logger.warning("Элемент классификации без сообщений: %s", source_ids)
            continue
        related_case = None
        if item.get("related_case_id"):
            try:
                related_case = db.get(Case, uuid.UUID(item["related_case_id"]))
            except (ValueError, TypeError):
                related_case = None
        if (
            related_case is not None
            and related_case.company_id == company.id
            and related_case.status == CaseStatus.awaiting_clarification
        ):
            _handle_awaiting_response(
                db,
                parent=related_case,
                chat=chat,
                company=company,
                item=item,
                item_messages=item_messages,
                runs=runs,
                now=now,
            )
            continue
        _handle_new_case_item(
            db,
            chat=chat,
            company=company,
            item=item,
            item_messages=item_messages,
            runs=runs,
            now=now,
        )
    db.flush()


def classify_inbound_message(
    db: Session,
    inbound_message_id: uuid.UUID | str,
    llm: ClassifierLLM | None = None,
) -> None:
    """Классифицировать одно входящее сообщение (обёртка над classify_bundle)."""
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

    classify_bundle(db, [message], chat, company, llm=llm)
