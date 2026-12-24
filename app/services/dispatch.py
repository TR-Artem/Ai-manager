"""Action engine: исполнение решения по обращению (Битрикс24, ответы клиенту, ручная проверка)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.labels import bitrix_status_label, label_required_data_list
from app.models import (
    AiRun,
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    InboundMessage,
    OutboundMessage,
    Subcategory,
)
from app.models.enums import (
    CaseStatus,
    ManualReviewReason,
    MessageClass,
    NotificationKind,
    RecommendedAction,
)
from app.services.audit import record_audit
from app.services.bitrix_client import get_bitrix_client
from app.services.manual_review import ensure_case_manual_review
from app.services.notifications import get_or_create_notification
from app.services.outbound import (
    enqueue_clarification_outbound,
    get_or_create_outbound,
    render_template,
)
from app.services.outbox import enqueue_outbox
from app.services.routing import (
    RouteResolution,
    automation_disabled_scope,
    find_risk_manager,
    resolve_route,
)
from app.services.sla import add_working_minutes, get_working_hours

logger = logging.getLogger("app.dispatch")

TERMINAL_TASK_STATUSES = {
    CaseStatus.transferred_to_crm,
    CaseStatus.in_progress,
    CaseStatus.done,
    CaseStatus.closed,
}
CLOSED_RESULT_ACTIONS = {"no_action", "comment_added", "status_reported", "merged_to_parent"}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _case_messages(db: Session, case_id: uuid.UUID) -> list[InboundMessage]:
    stmt = (
        select(InboundMessage)
        .join(CaseMessage, CaseMessage.message_id == InboundMessage.id)
        .where(CaseMessage.case_id == case_id)
        .order_by(
            func.coalesce(InboundMessage.sent_at, InboundMessage.created_at),
            InboundMessage.created_at,
            InboundMessage.id,
        )
    )
    return list(db.scalars(stmt).all())


def _chat_target(
    db: Session,
    case: Case,
    messages: list[InboundMessage],
) -> tuple[Any, str] | None:
    if case.chat_id is not None:
        chat = db.get(Chat, case.chat_id)
        if chat is not None:
            return chat.channel, chat.external_chat_id
    if messages:
        first = messages[0]
        return first.channel, first.external_chat_id
    return None


def _case_proposal(
    case: Case,
    category: Category | None,
    subcategory: Subcategory | None,
) -> dict[str, Any]:
    return {
        "message_class": case.message_class.value if case.message_class else None,
        "category": category.code if category is not None else None,
        "subcategory": subcategory.code if subcategory is not None else None,
        "confidence": case.confidence,
        "recommended_action": (case.recommended_action.value if case.recommended_action else None),
        "summary": case.summary,
        "classifier_reason": case.reason,
    }


def _fail_manual(
    db: Session,
    case: Case,
    *,
    manual_reason: ManualReviewReason,
    payload: dict[str, Any],
    assigned_to: uuid.UUID | None = None,
    action: str = "manual_review_created",
) -> None:
    case.status = CaseStatus.error_manual_review
    db.flush()
    item = ensure_case_manual_review(
        db,
        case_id=case.id,
        reason=manual_reason,
        proposed_payload=payload,
        assigned_to=assigned_to,
    )
    record_audit(
        db,
        action,
        entity_type="case",
        entity_id=str(case.id),
        details={
            "reason": manual_reason.value,
            "manual_review_id": str(item.id),
            "proposed_reason": payload.get("reason"),
            "assigned_to": str(assigned_to) if assigned_to else None,
        },
    )
    logger.info(
        "Кейс %s переведён в ручную проверку: reason=%s detail=%s",
        case.id,
        manual_reason.value,
        payload.get("reason"),
    )


def _build_title(summary: str | None, subcategory: Subcategory | None, company_name: str) -> str:
    subject = (summary or (subcategory.name if subcategory is not None else "Обращение")).strip()
    suffix = f" — {company_name}"
    if len(suffix) >= 255:
        return suffix.strip()[:255]
    max_subject = 255 - len(suffix)
    if len(subject) > max_subject:
        subject = subject[: max(1, max_subject - 1)].rstrip() + "…"
    return f"{subject}{suffix}"


def _format_dt(value: datetime | None) -> str:
    return value.isoformat() if value is not None else "—"


def _build_description(
    *,
    case: Case,
    company: Company,
    chat: Chat | None,
    messages: list[InboundMessage],
    category: Category,
    subcategory: Subcategory,
    action: str,
) -> str:
    lines: list[str] = []
    lines.append(f"Суть: {case.summary or '—'}")
    lines.append(f"Класс: {case.message_class.value if case.message_class else '—'}")
    confidence = f"{case.confidence:.2f}" if case.confidence is not None else "—"
    lines.append(f"Уверенность: {confidence}")
    lines.append(f"Причина: {case.reason or '—'}")
    lines.append(
        "Рекомендованное действие: "
        f"{case.recommended_action.value if case.recommended_action else '—'} "
        f"(исполняется: {action})"
    )
    if case.message_class == MessageClass.consultation:
        lines.append("Консультация: ответ согласует специалист (без рекомендаций от AI).")
    lines.append("")
    lines.append("Исходные сообщения:")
    if not messages:
        lines.append("- —")
    for message in messages:
        author = message.author_name or message.author_external_id or "неизвестно"
        text = (message.text or "").strip() or "(без текста)"
        lines.append(f"- [{author}, {_format_dt(message.sent_at or message.created_at)}] {text}")
        if message.quote:
            lines.append(f"  Цитата: {message.quote}")
    lines.append("")
    lines.append(f"Компания: {company.name}")
    channel = (
        chat.channel.value if chat is not None else (messages[0].channel.value if messages else "—")
    )
    external_chat_id = (
        chat.external_chat_id
        if chat is not None
        else (messages[0].external_chat_id if messages else "—")
    )
    chat_title = f" ({chat.title})" if chat is not None and chat.title else ""
    lines.append(f"Чат/канал: {channel} / {external_chat_id}{chat_title}")
    lines.append(f"Категория: {category.code} / {category.name}")
    lines.append(f"Подкатегория: {subcategory.code} / {subcategory.name}")
    missing_labels = label_required_data_list(list(case.missing_data or []))
    lines.append(f"Недостающие данные: {', '.join(missing_labels) if missing_labels else 'нет'}")
    attachments: list[dict[str, Any]] = []
    for message in messages:
        for attachment in message.attachments or []:
            if isinstance(attachment, dict):
                attachments.append(
                    {
                        "message_id": message.external_message_id,
                        "name": attachment.get("name"),
                        "type": attachment.get("type"),
                        "url": attachment.get("url"),
                    }
                )
            else:
                attachments.append(
                    {"message_id": message.external_message_id, "name": str(attachment)}
                )
    if attachments:
        lines.append(f"Вложения: {attachments}")
    lines.append("")
    lines.append("Создано AI-диспетчером, требуется проверка специалистом.")
    return "\n".join(lines)


def _collect_attachments(messages: list[InboundMessage]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        for attachment in message.attachments or []:
            if isinstance(attachment, dict):
                result.append(
                    {
                        "message_id": message.external_message_id,
                        "type": attachment.get("type"),
                        "name": attachment.get("name"),
                        "url": attachment.get("url"),
                    }
                )
            else:
                result.append({"message_id": message.external_message_id, "name": str(attachment)})
    return result


def _dispatch_no_action(
    db: Session,
    *,
    case: Case,
    category: Category | None,
    subcategory: Subcategory | None,
    now: datetime,
) -> None:
    case.status = CaseStatus.closed
    case.closed_at = now
    case.result_action = "no_action"
    db.flush()
    record_audit(
        db,
        "case_closed_informational",
        entity_type="case",
        entity_id=str(case.id),
        details={
            **_case_proposal(case, category, subcategory),
            "result_action": "no_action",
        },
    )


def _dispatch_create_task(
    db: Session,
    *,
    case: Case,
    company: Company,
    chat: Chat | None,
    category: Category | None,
    subcategory: Subcategory | None,
    messages: list[InboundMessage],
    assignee_override: uuid.UUID | str | None,
    force_action: str | None,
    now: datetime,
) -> None:
    proposal = _case_proposal(case, category, subcategory)
    if category is None or subcategory is None:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.other,
            payload={"reason": "missing_category_or_subcategory", **proposal},
        )
        return

    route: RouteResolution = resolve_route(
        db,
        company_id=company.id,
        category_id=category.id,
        subcategory_id=subcategory.id,
        assignee_override=assignee_override,
        now=now,
    )
    if not route.ok or route.rule is None or route.employee is None:
        reason = route.manual_reason or ManualReviewReason.other
        payload = {**route.details, **proposal}
        payload["reason"] = route.reason or payload.get("reason")
        _fail_manual(db, case, manual_reason=reason, payload=payload)
        return

    rule = route.rule
    employee = route.employee
    working_hours = get_working_hours(db)
    sla_due_at = add_working_minutes(now, int(rule.sla_minutes or 0), working_hours)
    priority = route.priority if route.priority is not None else 1
    client = get_bitrix_client()
    department_id = route.department.id if route.department is not None else rule.department_id

    reused = False
    if case.bitrix_task_id is not None:
        task_id = int(case.bitrix_task_id)
        reused = True
        record_audit(
            db,
            "task_duplicate_prevented",
            entity_type="task",
            entity_id=str(task_id),
            details={
                "case_id": str(case.id),
                "task_id": task_id,
                "company_id": str(company.id),
                "source": "case_bitrix_task_id",
            },
        )
    else:
        found_tasks = client.list_tasks({"UF_AI_CASE_ID": str(case.id)}, limit=10, offset=0)
        if found_tasks:
            task_id = int(found_tasks[0]["id"])
            reused = True
            record_audit(
                db,
                "task_duplicate_prevented",
                entity_type="task",
                entity_id=str(task_id),
                details={
                    "case_id": str(case.id),
                    "task_id": task_id,
                    "company_id": str(company.id),
                    "source": "uf_ai_case_id",
                },
            )
        else:
            tags = [
                "ai-created",
                f"case:{case.id}",
                f"category:{category.code}",
                f"classifier:{case.classifier_version or 'unknown'}",
            ]
            if case.message_class == MessageClass.claim:
                tags.append("quality-control")
            fields: dict[str, Any] = {
                "TITLE": _build_title(case.summary, subcategory, company.name),
                "DESCRIPTION": _build_description(
                    case=case,
                    company=company,
                    chat=chat,
                    messages=messages,
                    category=category,
                    subcategory=subcategory,
                    action="create_task",
                ),
                "RESPONSIBLE_ID": employee.bitrix_user_id,
                "CREATED_BY": settings.BITRIX_SERVICE_USER_ID,
                "DEADLINE": sla_due_at.isoformat(),
                "PRIORITY": priority,
                "TAGS": tags,
                "UF_AI_CASE_ID": str(case.id),
                "UF_AI_CATEGORY": category.code,
                "UF_AI_SUBCATEGORY": subcategory.code,
                "UF_AI_CLASSIFIER_VERSION": case.classifier_version or "",
                "UF_AI_CREATED": True,
                "UF_AI_CHANNEL": (
                    chat.channel.value
                    if chat is not None
                    else (messages[0].channel.value if messages else "")
                ),
                "UF_AI_CHAT_ID": (
                    chat.external_chat_id
                    if chat is not None
                    else (messages[0].external_chat_id if messages else "")
                ),
                "UF_AI_MESSAGE_ID": messages[0].external_message_id if messages else "",
            }
            attachments = _collect_attachments(messages)
            if attachments:
                fields["UF_AI_ATTACHMENTS"] = attachments
            crm_company_id = (company.settings or {}).get("bitrix_crm_company_id")
            if crm_company_id:
                fields["UF_CRM_TASK"] = [f"CO:{crm_company_id}"]
            task = client.add_task(fields)
            task_id = int(task["id"])

    case.bitrix_task_id = task_id
    case.status = CaseStatus.transferred_to_crm
    case.transferred_at = now
    case.sla_due_at = sla_due_at
    case.assignee_employee_id = employee.id
    case.department_id = department_id
    db.flush()

    record_audit(
        db,
        "task_created",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "case_id": str(case.id),
            "task_id": task_id,
            "assignee_employee_id": str(employee.id),
            "assignee_bitrix_user_id": employee.bitrix_user_id,
            "rule_id": str(rule.id),
            "department_id": str(department_id),
            "sla_due_at": sla_due_at.isoformat(),
            "priority": priority,
            "reused": reused,
        },
    )

    notification, notification_created = get_or_create_notification(
        db,
        case_id=case.id,
        employee_id=employee.id,
        kind=NotificationKind.assignee_notified,
        payload={
            "task_id": task_id,
            "rule_id": str(rule.id),
            "department_id": str(department_id),
            "sla_due_at": sla_due_at.isoformat(),
        },
    )
    if notification_created:
        record_audit(
            db,
            "assignee_notified",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "notification_id": str(notification.id),
                "employee_id": str(employee.id),
                "assignee_bitrix_user_id": employee.bitrix_user_id,
                "task_id": task_id,
                "kind": NotificationKind.assignee_notified.value,
            },
        )

    target = _chat_target(db, case, messages)
    if target is None:
        logger.warning(
            "Кейс %s: не найден чат для подтверждения, исходящее сообщение не создано", case.id
        )
        return
    channel, external_chat_id = target
    template_code = (
        "confirmation_consultation_registered"
        if case.message_class == MessageClass.consultation
        else "confirmation_task_registered"
    )
    confirmation_text = render_template(db, template_code, {})
    outbound = get_or_create_outbound(
        db,
        case=case,
        channel=channel,
        external_chat_id=external_chat_id,
        message_type="text",
        text=confirmation_text,
        idempotency_key=f"outbound:{case.id}:confirmation",
    )
    logger.info(
        "Кейс %s: задача %s создана/привязана, подтверждение outbound=%s",
        case.id,
        task_id,
        outbound.id,
    )


def _next_clarification_key(
    db: Session,
    case: Case,
    manual_review_id: uuid.UUID | None,
) -> str | None:
    base = f"outbound:{case.id}:clarification"
    existing = db.scalars(
        select(OutboundMessage).where(OutboundMessage.idempotency_key.like(f"{base}%"))
    ).all()
    if manual_review_id is not None:
        return f"{base}:mr:{manual_review_id}"
    if not existing:
        return base
    # Повторный dispatch того же уточнения не создаёт новое исходящее сообщение.
    return None


def _dispatch_clarify(
    db: Session,
    *,
    case: Case,
    category: Category | None,
    subcategory: Subcategory | None,
    messages: list[InboundMessage],
    manual_review_id: uuid.UUID | None,
    now: datetime,
) -> None:
    proposal = _case_proposal(case, category, subcategory)
    missing = list(case.missing_data or [])
    if not missing:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.other,
            payload={"reason": "missing_data_empty", **proposal},
        )
        return
    target = _chat_target(db, case, messages)
    if target is None:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.other,
            payload={"reason": "missing_chat", **proposal},
        )
        return
    channel, external_chat_id = target
    key = _next_clarification_key(db, case, manual_review_id)
    if key is None:
        case.status = CaseStatus.awaiting_clarification
        db.flush()
        logger.info("Кейс %s уже уточняется, повторное исходящее не создаётся", case.id)
        return
    outbound = enqueue_clarification_outbound(
        db,
        case=case,
        channel=channel,
        external_chat_id=external_chat_id,
        idempotency_key=key,
    )
    case.status = CaseStatus.awaiting_clarification
    db.flush()
    record_audit(
        db,
        "clarification_sent",
        entity_type="case",
        entity_id=str(case.id),
        details={
            "outbound_message_id": str(outbound.id),
            "idempotency_key": key,
            "missing_data": missing,
        },
    )


def _comment_text(comment: dict[str, Any]) -> str:
    for key in ("postMessage", "POST_MESSAGE", "text", "TEXT"):
        value = comment.get(key)
        if isinstance(value, str):
            return value
    return ""


def _dispatch_append(
    db: Session,
    *,
    case: Case,
    company: Company,
    category: Category | None,
    subcategory: Subcategory | None,
    messages: list[InboundMessage],
    now: datetime,
) -> None:
    proposal = _case_proposal(case, category, subcategory)
    if case.related_case_id is None:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.unclear_link,
            payload={"reason": "related_case_missing", **proposal},
        )
        return
    related = db.get(Case, case.related_case_id)
    if related is None or related.company_id != case.company_id or related.id == case.id:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.unclear_link,
            payload={
                "reason": "related_case_not_found",
                "related_case_id": str(case.related_case_id),
                **proposal,
            },
        )
        return

    if related.status == CaseStatus.awaiting_clarification:
        _merge_into_awaiting_parent(
            db,
            child=case,
            parent=related,
            messages=messages,
            now=now,
        )
        return

    if related.bitrix_task_id is None:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.unclear_link,
            payload={
                "reason": "related_has_no_task",
                "related_case_id": str(related.id),
                **proposal,
            },
        )
        return

    client = get_bitrix_client()
    if case.message_class == MessageClass.clarification:
        task = client.get_task(related.bitrix_task_id)
        status_code = task.get("status") if isinstance(task, dict) else None
        status_label = bitrix_status_label(status_code)
        text = render_template(db, "clarification_status_reply", {"status_label": status_label})
        target = _chat_target(db, case, messages)
        if target is None:
            _fail_manual(
                db,
                case,
                manual_reason=ManualReviewReason.other,
                payload={"reason": "missing_chat", **proposal},
            )
            return
        channel, external_chat_id = target
        outbound = get_or_create_outbound(
            db,
            case=case,
            channel=channel,
            external_chat_id=external_chat_id,
            message_type="text",
            text=text,
            idempotency_key=f"outbound:{case.id}:status_reply",
        )
        case.status = CaseStatus.closed
        case.closed_at = now
        case.result_action = "status_reported"
        case.related_case_id = related.id
        db.flush()
        record_audit(
            db,
            "status_reply_sent",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "related_case_id": str(related.id),
                "related_task_id": related.bitrix_task_id,
                "bitrix_status": status_code,
                "status_label": status_label,
                "outbound_message_id": str(outbound.id),
            },
        )
        repeat_employee_id = related.assignee_employee_id or case.assignee_employee_id
        repeat_notification, repeat_created = get_or_create_notification(
            db,
            case_id=case.id,
            employee_id=repeat_employee_id,
            kind=NotificationKind.repeat_question,
            payload={
                "reason": "repeat_question",
                "related_case_id": str(related.id),
                "related_task_id": related.bitrix_task_id,
                "bitrix_status": status_code,
                "status_label": status_label,
            },
        )
        if repeat_created:
            record_audit(
                db,
                "repeat_question_created",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "notification_id": str(repeat_notification.id),
                    "related_case_id": str(related.id),
                    "employee_id": str(repeat_employee_id) if repeat_employee_id else None,
                    "bitrix_status": status_code,
                },
            )
        return

    marker = f"[ai-case:{case.id}]"
    comments = client.get_comments(related.bitrix_task_id)
    already_exists = any(marker in _comment_text(comment) for comment in comments)
    if not already_exists:
        texts = [
            message.text.strip() for message in messages if message.text and message.text.strip()
        ]
        messages_text = " / ".join(texts) if texts else "—"
        summary_text = case.summary or "—"
        comment_body = f"{marker} Дополнение: {messages_text} (summary: {summary_text})"
        comment_id = client.add_comment(
            related.bitrix_task_id,
            settings.BITRIX_SERVICE_USER_ID,
            comment_body,
        )
        record_audit(
            db,
            "case_comment_added",
            entity_type="case",
            entity_id=str(case.id),
            details={
                "related_case_id": str(related.id),
                "related_task_id": related.bitrix_task_id,
                "comment_id": comment_id,
                "marker": marker,
            },
        )
    else:
        logger.info("Комментарий %s уже существует у задачи %s", marker, related.bitrix_task_id)
        record_audit(
            db,
            "comment_duplicate_prevented",
            entity_type="task",
            entity_id=str(related.bitrix_task_id),
            details={
                "case_id": str(case.id),
                "related_case_id": str(related.id),
                "task_id": related.bitrix_task_id,
                "company_id": str(company.id),
                "marker": marker,
            },
        )
    case.status = CaseStatus.closed
    case.closed_at = now
    case.result_action = "comment_added"
    case.related_case_id = related.id
    db.flush()


def _merge_into_awaiting_parent(
    db: Session,
    *,
    child: Case,
    parent: Case,
    messages: list[InboundMessage],
    now: datetime,
) -> None:
    """Fallback: append_to_case для родителя в awaiting_clarification обновляет родителя."""
    for message in messages:
        existing_link = db.scalar(select(CaseMessage).where(CaseMessage.message_id == message.id))
        if existing_link is None:
            db.add(CaseMessage(case_id=parent.id, message_id=message.id))
        else:
            existing_link.case_id = parent.id
        message.case_id = parent.id
        message.processing_status = "classified"
    if child.required_data:
        parent.required_data = list(child.required_data)
    parent.missing_data = list(child.missing_data or [])
    if child.confidence is not None:
        parent.confidence = child.confidence
    if child.urgency is not None:
        parent.urgency = child.urgency
    if child.reason:
        parent.reason = child.reason
    if child.ai_output is not None:
        parent.ai_output = child.ai_output
    if child.summary and not parent.summary:
        parent.summary = child.summary
    parent.classified_at = now
    db.execute(update(AiRun).where(AiRun.case_id == child.id).values(case_id=parent.id))
    db.flush()

    company = db.get(Company, parent.company_id)
    chat = db.get(Chat, parent.chat_id) if parent.chat_id else None
    category = db.get(Category, parent.category_id) if parent.category_id else None
    scope = automation_disabled_scope(
        db,
        company=company,
        chat=chat,
        category=category,
    )
    first_message_id = str(messages[0].id) if messages else str(child.id)
    if scope is not None:
        parent.status = CaseStatus.error_manual_review
        _fail_manual(
            db,
            parent,
            manual_reason=ManualReviewReason.other,
            payload={
                "reason": "automation_disabled",
                "scope": scope,
                **_case_proposal(parent, category, None),
            },
        )
    elif not parent.missing_data:
        parent.status = CaseStatus.classified
        parent.recommended_action = RecommendedAction.create_task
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
            details={"message_id": first_message_id, "child_case_id": str(child.id)},
        )
    else:
        parent.status = CaseStatus.awaiting_clarification
        target = _chat_target(db, parent, messages)
        if target is not None:
            channel, external_chat_id = target
            enqueue_clarification_outbound(
                db,
                case=parent,
                channel=channel,
                external_chat_id=external_chat_id,
                idempotency_key=f"outbound:{parent.id}:clarification:{first_message_id}",
            )
        record_audit(
            db,
            "clarification_still_missing",
            entity_type="case",
            entity_id=str(parent.id),
            details={
                "message_id": first_message_id,
                "missing_data": list(parent.missing_data or []),
                "child_case_id": str(child.id),
            },
        )
    child.status = CaseStatus.closed
    child.closed_at = now
    child.result_action = "merged_to_parent"
    child.related_case_id = parent.id
    db.flush()


def _dispatch_escalate(
    db: Session,
    *,
    case: Case,
    category: Category | None,
    subcategory: Subcategory | None,
    force_action: str | None,
) -> None:
    proposal = _case_proposal(case, category, subcategory)
    high_risk = case.message_class == MessageClass.claim or force_action == "escalate_human"
    if high_risk:
        manager = find_risk_manager(
            db,
            case.company_id,
            case.category_id,
            case.subcategory_id,
        )
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.claim_high_risk,
            payload={"reason": "claim_high_risk", **proposal},
            assigned_to=manager.id if manager is not None else None,
        )
        notification, created = get_or_create_notification(
            db,
            case_id=case.id,
            employee_id=manager.id if manager is not None else None,
            kind=NotificationKind.quality_control,
            payload={"reason": "claim", "manual_review_reason": "claim_high_risk"},
        )
        if created:
            record_audit(
                db,
                "quality_control_created",
                entity_type="case",
                entity_id=str(case.id),
                details={
                    "notification_id": str(notification.id),
                    "employee_id": str(manager.id) if manager is not None else None,
                    "reason": "claim",
                },
            )
    else:
        _fail_manual(
            db,
            case,
            manual_reason=ManualReviewReason.other,
            payload={"reason": "escalated_by_classifier", **proposal},
        )


def dispatch_case(
    db: Session,
    case_id: uuid.UUID | str,
    force_action: str | None = None,
    *,
    assignee_override: uuid.UUID | str | None = None,
    manual_review_id: uuid.UUID | str | None = None,
) -> None:
    """Исполнить действие по кейсу (идемпотентно, без commit — коммитит outbox)."""
    case_uuid = _parse_uuid(case_id)
    if case_uuid is None:
        raise ValueError(f"Некорректный case_id: {case_id!r}")
    case = db.get(Case, case_uuid)
    if case is None:
        logger.warning("case %s не найден", case_uuid)
        return

    override_uuid = _parse_uuid(assignee_override)
    manual_review_uuid = _parse_uuid(manual_review_id)
    now = _utcnow()

    action = force_action or (
        case.recommended_action.value if case.recommended_action is not None else None
    )
    if action is None:
        company = db.get(Company, case.company_id)
        if company is not None:
            _fail_manual(
                db,
                case,
                manual_reason=ManualReviewReason.other,
                payload={"reason": "missing_action"},
            )
        return

    if action == RecommendedAction.create_task.value and case.status in TERMINAL_TASK_STATUSES:
        logger.info(
            "Кейс %s уже в статусе %s (task=%s), повтор пропущен",
            case.id,
            case.status,
            case.bitrix_task_id,
        )
        return
    if case.status == CaseStatus.closed and case.result_action in CLOSED_RESULT_ACTIONS:
        logger.info("Кейс %s уже закрыт (%s), повтор пропущен", case.id, case.result_action)
        return

    company = db.get(Company, case.company_id)
    if company is None:
        raise RuntimeError(f"Компания кейса {case.id} не найдена")
    chat = db.get(Chat, case.chat_id) if case.chat_id is not None else None
    category = db.get(Category, case.category_id) if case.category_id is not None else None
    subcategory = (
        db.get(Subcategory, case.subcategory_id) if case.subcategory_id is not None else None
    )
    messages = _case_messages(db, case.id)

    if force_action is None:
        scope = automation_disabled_scope(
            db,
            company=company,
            chat=chat,
            category=category,
        )
        if scope is not None:
            _fail_manual(
                db,
                case,
                manual_reason=ManualReviewReason.other,
                payload={
                    "reason": "automation_disabled",
                    "scope": scope,
                    **_case_proposal(case, category, subcategory),
                },
            )
            return

    if action == RecommendedAction.no_action.value:
        _dispatch_no_action(db, case=case, category=category, subcategory=subcategory, now=now)
        return
    if action == RecommendedAction.create_task.value:
        _dispatch_create_task(
            db,
            case=case,
            company=company,
            chat=chat,
            category=category,
            subcategory=subcategory,
            messages=messages,
            assignee_override=override_uuid,
            force_action=force_action,
            now=now,
        )
        return
    if action == RecommendedAction.clarify_client.value:
        _dispatch_clarify(
            db,
            case=case,
            category=category,
            subcategory=subcategory,
            messages=messages,
            manual_review_id=manual_review_uuid,
            now=now,
        )
        return
    if action == RecommendedAction.append_to_case.value:
        _dispatch_append(
            db,
            case=case,
            company=company,
            category=category,
            subcategory=subcategory,
            messages=messages,
            now=now,
        )
        return
    if action == RecommendedAction.escalate_human.value:
        _dispatch_escalate(
            db,
            case=case,
            category=category,
            subcategory=subcategory,
            force_action=force_action,
        )
        return
    _fail_manual(
        db,
        case,
        manual_reason=ManualReviewReason.other,
        payload={"reason": "unknown_action", "action": action},
    )
