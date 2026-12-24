"""Очередь ручной проверки (трекер) и список обращений."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case as sa_case
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models import (
    Case,
    CaseMessage,
    Category,
    Chat,
    Company,
    Employee,
    InboundMessage,
    ManualReviewItem,
    RawEvent,
    Subcategory,
)
from app.models.enums import (
    CaseStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    RecommendedAction,
)
from app.services.audit import record_audit
from app.services.outbox import enqueue_outbox
from app.services.routing import find_routing_rule
from app.web.utils import (
    add_flash,
    check_csrf,
    forbidden_response,
    form_text,
    read_form,
    render,
    require_roles,
)

tracker_router = APIRouter(include_in_schema=False)

RESOLUTION_ACTIONS = [
    RecommendedAction.create_task.value,
    RecommendedAction.append_to_case.value,
    RecommendedAction.clarify_client.value,
    RecommendedAction.no_action.value,
]


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _category_maps(db: Session) -> tuple[list[Category], dict[uuid.UUID, Category]]:
    categories = list(
        db.scalars(select(Category).order_by(Category.sort_order, Category.code)).all()
    )
    return categories, {category.id: category for category in categories}


def _subcategories(db: Session) -> list[Subcategory]:
    return list(db.scalars(select(Subcategory).order_by(Subcategory.code)).all())


def _phone_options(db: Session) -> list[dict[str, Any]]:
    employees = list(
        db.scalars(
            select(Employee).where(Employee.is_active.is_(True)).order_by(Employee.full_name)
        ).all()
    )
    return [
        {
            "id": str(employee.id),
            "label": (
                f"{employee.full_name} (Bitrix {employee.bitrix_user_id})"
                + ("" if employee.is_available else " — недоступен")
            ),
        }
        for employee in employees
    ]


def _raw_payload_view(item: ManualReviewItem) -> dict[str, Any]:
    payload = item.proposed_payload or {}
    return payload if isinstance(payload, dict) else {}


def _resolve_chat_and_company(
    db: Session,
    case: Case | None,
    raw_event: RawEvent | None,
) -> tuple[Chat | None, Company | None]:
    chat: Chat | None = None
    company: Company | None = None
    if case is not None:
        if case.chat_id is not None:
            chat = db.get(Chat, case.chat_id)
        company = db.get(Company, case.company_id)
    if chat is None and raw_event is not None and isinstance(raw_event.payload, dict):
        channel = raw_event.payload.get("channel")
        chat_id = raw_event.payload.get("chat_id")
        if channel and chat_id:
            chat = db.scalar(
                select(Chat).where(
                    Chat.channel == channel,
                    Chat.external_chat_id == str(chat_id),
                )
            )
            if chat is not None and company is None:
                company = db.get(Company, chat.company_id)
    return chat, company


def _conversation(db: Session, chat: Chat | None) -> list[dict[str, Any]]:
    if chat is None:
        return []
    rows = list(
        db.scalars(
            select(InboundMessage)
            .where(
                InboundMessage.channel == chat.channel,
                InboundMessage.external_chat_id == chat.external_chat_id,
            )
            .order_by(
                func.coalesce(InboundMessage.sent_at, InboundMessage.created_at).desc(),
                InboundMessage.created_at.desc(),
            )
            .limit(10)
        ).all()
    )
    rows.reverse()
    return [
        {
            "direction": row.direction.value,
            "author": row.author_name or row.author_external_id or "—",
            "text": row.text or "",
            "sent_at": row.sent_at or row.created_at,
            "message_type": row.message_type,
        }
        for row in rows
    ]


def _first_case_message(db: Session, case: Case | None) -> InboundMessage | None:
    if case is None:
        return None
    return db.scalar(
        select(InboundMessage)
        .join(CaseMessage, CaseMessage.message_id == InboundMessage.id)
        .where(CaseMessage.case_id == case.id)
        .order_by(InboundMessage.created_at)
        .limit(1)
    )


def _build_view(
    db: Session,
    item: ManualReviewItem,
    *,
    form_values: dict[str, Any] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    case = db.get(Case, item.case_id) if item.case_id else None
    raw_event = db.get(RawEvent, item.raw_event_id) if item.raw_event_id else None
    chat, company = _resolve_chat_and_company(db, case, raw_event)
    raw_payload = raw_event.payload if raw_event and isinstance(raw_event.payload, dict) else {}
    first_case_msg = _first_case_message(db, case)
    original = {
        "text": raw_payload.get("text") or (first_case_msg.text if first_case_msg else None),
        "author": (
            raw_payload.get("author")
            or (
                {
                    "id": first_case_msg.author_external_id,
                    "name": first_case_msg.author_name,
                }
                if first_case_msg
                else None
            )
        ),
        "timestamp": raw_payload.get("timestamp")
        or (
            (first_case_msg.sent_at or first_case_msg.created_at).isoformat()
            if first_case_msg
            else None
        ),
        "channel": raw_payload.get("channel") or (chat.channel.value if chat else None),
        "chat_id": raw_payload.get("chat_id") or (chat.external_chat_id if chat else None),
        "message_id": raw_payload.get("message_id")
        or (first_case_msg.external_message_id if first_case_msg else None),
    }
    categories, category_by_id = _category_maps(db)
    subcategories = _subcategories(db)
    category_by_code = {category.code: category for category in categories}
    subcategory_by_id = {subcategory.id: subcategory for subcategory in subcategories}
    subcategory_by_code = {
        (subcategory.category_id, subcategory.code): subcategory for subcategory in subcategories
    }

    proposed_payload = _raw_payload_view(item)
    proposed_class = proposed_payload.get("message_class") or (
        case.message_class.value if case and case.message_class else None
    )
    proposed_category_code = proposed_payload.get("category")
    proposed_subcategory_code = proposed_payload.get("subcategory")
    if case is not None:
        case_category = category_by_id.get(case.category_id) if case.category_id else None
        case_subcategory = (
            subcategory_by_id.get(case.subcategory_id) if case.subcategory_id else None
        )
    else:
        case_category = None
        case_subcategory = None
    proposed_category = case_category or (
        category_by_code.get(str(proposed_category_code)) if proposed_category_code else None
    )
    proposed_subcategory = case_subcategory
    if proposed_subcategory is None and proposed_category is not None and proposed_subcategory_code:
        proposed_subcategory = subcategory_by_code.get(
            (proposed_category.id, str(proposed_subcategory_code))
        )
    proposed_action = proposed_payload.get("recommended_action") or (
        case.recommended_action.value if case and case.recommended_action else None
    )
    confidence = proposed_payload.get("confidence")
    if confidence is None and case is not None:
        confidence = case.confidence
    assigned_employee = db.get(Employee, item.assigned_to) if item.assigned_to else None
    raw_event_view = {
        "id": str(raw_event.id) if raw_event else None,
        "payload": raw_payload,
    }
    view = {
        "item": item,
        "case": case,
        "company": company,
        "chat": chat,
        "original": original,
        "conversation": _conversation(db, chat),
        "proposed": {
            "reason": item.reason.value,
            "message_class": proposed_class,
            "category_code": proposed_category.code
            if proposed_category
            else proposed_category_code,
            "category_name": proposed_category.name if proposed_category else None,
            "subcategory_code": (
                proposed_subcategory.code if proposed_subcategory else proposed_subcategory_code
            ),
            "subcategory_name": proposed_subcategory.name if proposed_subcategory else None,
            "recommended_action": proposed_action,
            "confidence": confidence,
            "summary": proposed_payload.get("summary") or (case.summary if case else None),
            "classifier_reason": proposed_payload.get("classifier_reason")
            or proposed_payload.get("reason"),
            "errors": proposed_payload.get("errors"),
            "raw_output": proposed_payload.get("raw_output"),
            "scope": proposed_payload.get("scope"),
            "mode": proposed_payload.get("mode"),
            "confidence_band": proposed_payload.get("confidence_band"),
        },
        "assigned_to_name": assigned_employee.full_name if assigned_employee else None,
        "raw_event": raw_event_view,
        "case_status": case.status.value if case else None,
        "bitrix_task_id": case.bitrix_task_id if case else None,
        "related_case_id": str(case.related_case_id) if case and case.related_case_id else None,
        "categories": categories,
        "subcategories": subcategories,
        "employees": _phone_options(db),
        "resolution_actions": RESOLUTION_ACTIONS,
        "message_classes": [item.value for item in MessageClass],
        "errors": errors or [],
    }
    if form_values is None:
        default_action = proposed_action
        if default_action not in RESOLUTION_ACTIONS:
            default_action = RecommendedAction.create_task.value
        form_values = {
            "decision": "confirm",
            "message_class": proposed_class or "",
            "category_id": str(proposed_category.id) if proposed_category else "",
            "subcategory_id": str(proposed_subcategory.id) if proposed_subcategory else "",
            "recommended_action": default_action,
            "primary_employee_id": "",
            "comment": "",
        }
    view["form_values"] = form_values
    return view


@tracker_router.get("/tracker/review", response_class=HTMLResponse)
def review_list(
    request: Request,
    status: str = "open",
    company_id: str | None = None,
    reason: str | None = None,
    resolved: str | None = None,
    user: dict = Depends(require_roles("admin", "tracker", "manager")),
    db: Session = Depends(get_db),
):
    stmt = select(ManualReviewItem)
    if status != "all":
        try:
            status_enum = ManualReviewStatus(status)
        except ValueError:
            status_enum = ManualReviewStatus.open
        stmt = stmt.where(ManualReviewItem.status == status_enum)
    company_uuid = _parse_uuid(company_id)
    if company_uuid is not None:
        stmt = stmt.outerjoin(Case, ManualReviewItem.case_id == Case.id).where(
            Case.company_id == company_uuid
        )
    if reason:
        try:
            reason_enum = ManualReviewReason(reason)
            stmt = stmt.where(ManualReviewItem.reason == reason_enum)
        except ValueError:
            pass
    stmt = stmt.order_by(
        sa_case((ManualReviewItem.reason == ManualReviewReason.claim_high_risk, 0), else_=1),
        ManualReviewItem.created_at.desc(),
    )
    items = list(db.scalars(stmt.limit(200)).all())
    views = [_build_view(db, item) for item in items]
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    return render(
        request,
        "tracker/review_list.html",
        {
            "views": views,
            "companies": companies,
            "filters": {
                "status": status,
                "company_id": company_id or "",
                "reason": reason or "",
            },
            "reasons": [reason.value for reason in ManualReviewReason],
            "resolved_flag": resolved,
        },
    )


@tracker_router.get("/tracker/review/{item_id}", response_class=HTMLResponse)
def review_detail(
    request: Request,
    item_id: str,
    user: dict = Depends(require_roles("admin", "tracker", "manager")),
    db: Session = Depends(get_db),
):
    item_uuid = _parse_uuid(item_id)
    item = db.get(ManualReviewItem, item_uuid) if item_uuid is not None else None
    if item is None:
        return render(
            request, "not_found.html", {"message": "Элемент очереди не найден"}, status_code=404
        )
    view = _build_view(db, item)
    return render(request, "tracker/review_detail.html", view)


def _validate_form_fields(
    db: Session,
    form,
    *,
    require_classification: bool,
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    values: dict[str, Any] = {}
    decision = form_text(form, "decision") or "confirm"
    if decision not in {"confirm", "correct"}:
        errors.append("Некорректное решение: допустимо confirm или correct")
    values["decision"] = decision
    comment = form_text(form, "comment")

    message_class_raw = form_text(form, "message_class")
    category_uuid = _parse_uuid(form_text(form, "category_id"))
    subcategory_uuid = _parse_uuid(form_text(form, "subcategory_id"))
    action_raw = form_text(form, "recommended_action")

    if require_classification:
        if message_class_raw not in {item.value for item in MessageClass}:
            errors.append("Выберите корректный класс обращения")
        category = db.get(Category, category_uuid) if category_uuid else None
        if category is None or not category.is_active:
            errors.append("Выберите активную категорию")
            category = None
        subcategory = db.get(Subcategory, subcategory_uuid) if subcategory_uuid else None
        if (
            subcategory is None
            or not subcategory.is_active
            or (category is not None and subcategory.category_id != category.id)
        ):
            errors.append("Выберите активную подкатегорию выбранной категории")
        if action_raw not in RESOLUTION_ACTIONS:
            errors.append(
                "Допустимые действия: create_task, append_to_case, clarify_client, no_action"
            )

    override_uuid = _parse_uuid(form_text(form, "primary_employee_id"))
    primary_raw = form_text(form, "primary_employee_id")
    if primary_raw and override_uuid is None:
        errors.append("Некорректный сотрудник для переопределения исполнителя")
    elif override_uuid is not None:
        employee = db.get(Employee, override_uuid)
        if employee is None:
            errors.append("Выбранный сотрудник не найден")

    values.update(
        {
            "message_class": message_class_raw,
            "category_id": form_text(form, "category_id"),
            "subcategory_id": form_text(form, "subcategory_id"),
            "recommended_action": action_raw,
            "primary_employee_id": primary_raw,
            "comment": comment,
            "decision": decision,
        }
    )
    return values, errors


@tracker_router.post("/tracker/review/{item_id}/resolve")
async def review_resolve(
    request: Request,
    item_id: str,
    user: dict = Depends(require_roles("admin", "tracker", "manager")),
    db: Session = Depends(get_db),
):
    form = await read_form(request)
    if not check_csrf(request, form):
        return forbidden_response(request, "Неверный CSRF-токен", status_code=403)
    item_uuid = _parse_uuid(item_id)
    item = db.get(ManualReviewItem, item_uuid) if item_uuid is not None else None
    if item is None:
        return render(
            request, "not_found.html", {"message": "Элемент очереди не найден"}, status_code=404
        )
    if item.status != ManualReviewStatus.open:
        add_flash(request, "Элемент уже обработан", "warning")
        return RedirectResponse("/tracker/review?resolved=0", status_code=302)

    case = db.get(Case, item.case_id) if item.case_id else None
    decision = form_text(form, "decision") or "confirm"

    def _render_error(values: dict[str, Any], errors: list[str]):
        view = _build_view(db, item, form_values=values, errors=errors)
        return render(request, "tracker/review_detail.html", view, status_code=400)

    if case is None:
        new_action = form_text(form, "recommended_action")
        if new_action not in RESOLUTION_ACTIONS:
            values, errors = _validate_form_fields(db, form, require_classification=False)
            if not errors:
                errors.append(
                    "Допустимые действия: create_task, append_to_case, clarify_client, no_action"
                )
            return _render_error(values, errors)
        values, errors = _validate_form_fields(db, form, require_classification=False)
        if errors:
            return _render_error(values, errors)
        override_uuid = _parse_uuid(values["primary_employee_id"])
        now = datetime.now(UTC)
        item.status = ManualReviewStatus.resolved
        item.resolved_by = _parse_uuid(user.get("employee_id"))
        item.resolved_at = now
        item.resolution = {
            "decision": decision,
            "changes": {},
            "comment": values["comment"],
            "primary_employee_override": str(override_uuid) if override_uuid else None,
            "final_action": new_action,
            "case_id": None,
        }
        record_audit(
            db,
            "manual_review_resolved",
            actor_type="user",
            actor_id=user.get("username"),
            entity_type="manual_review_item",
            entity_id=str(item.id),
            details=item.resolution,
        )
        db.commit()
        add_flash(request, "Элемент ручной проверки обработан")
        return RedirectResponse("/tracker/review?resolved=1", status_code=302)

    case_has_fields = (
        case.message_class is not None
        and case.category_id is not None
        and case.subcategory_id is not None
        and case.recommended_action is not None
        and case.recommended_action != RecommendedAction.escalate_human
    )
    use_form_fields = decision == "correct" or not case_has_fields
    if use_form_fields:
        values, errors = _validate_form_fields(db, form, require_classification=True)
        if errors:
            return _render_error(values, errors)
        final_class = MessageClass(values["message_class"])
        final_category_id = _parse_uuid(values["category_id"])
        final_subcategory_id = _parse_uuid(values["subcategory_id"])
        final_action = values["recommended_action"]
    else:
        values, errors = _validate_form_fields(db, form, require_classification=False)
        if errors:
            # подтверждение берёт поля кейса, но ошибки override всё равно важны
            view_values = {
                "decision": decision,
                "message_class": case.message_class.value if case.message_class else "",
                "category_id": str(case.category_id) if case.category_id else "",
                "subcategory_id": str(case.subcategory_id) if case.subcategory_id else "",
                "recommended_action": case.recommended_action.value
                if case.recommended_action
                else "create_task",
                "primary_employee_id": form_text(form, "primary_employee_id"),
                "comment": form_text(form, "comment"),
            }
            return _render_error(view_values, errors)
        final_class = case.message_class
        final_category_id = case.category_id
        final_subcategory_id = case.subcategory_id
        final_action = case.recommended_action.value

    override_uuid = _parse_uuid(values["primary_employee_id"])
    now = datetime.now(UTC)
    old_values = {
        "message_class": case.message_class.value if case.message_class else None,
        "category_id": str(case.category_id) if case.category_id else None,
        "subcategory_id": str(case.subcategory_id) if case.subcategory_id else None,
        "recommended_action": (case.recommended_action.value if case.recommended_action else None),
    }
    new_values = {
        "message_class": final_class.value if final_class else None,
        "category_id": str(final_category_id) if final_category_id else None,
        "subcategory_id": str(final_subcategory_id) if final_subcategory_id else None,
        "recommended_action": final_action,
    }
    changes = {
        key: {"from": old_values[key], "to": new_values[key]}
        for key in new_values
        if old_values[key] != new_values[key]
    }
    if use_form_fields:
        case.message_class = final_class
        case.category_id = final_category_id
        case.subcategory_id = final_subcategory_id
        case.recommended_action = RecommendedAction(final_action)
        old_missing = list(case.missing_data or [])
        rule = None
        if final_category_id is not None:
            rule = find_routing_rule(
                db,
                case.company_id,
                final_category_id,
                final_subcategory_id,
            )
        if rule is not None:
            case.required_data = list(rule.required_data or [])
            case.missing_data = [code for code in old_missing if code in case.required_data]
        else:
            case.required_data = []
            case.missing_data = []
    if values["comment"]:
        prefix = f"{case.reason} | Трекер: " if case.reason else "Трекер: "
        case.reason = f"{prefix}{values['comment']}"
    case.status = CaseStatus.classified
    case.classified_at = case.classified_at or now
    db.flush()

    item.status = ManualReviewStatus.resolved
    item.resolved_by = _parse_uuid(user.get("employee_id"))
    item.resolved_at = now
    item.resolution = {
        "decision": decision,
        "changes": changes,
        "comment": values["comment"],
        "primary_employee_override": str(override_uuid) if override_uuid else None,
        "final_action": final_action,
        "case_id": str(case.id),
    }
    enqueue_outbox(
        db,
        topic="case.dispatch",
        aggregate_type="case",
        aggregate_id=case.id,
        idempotency_key=f"case:{case.id}:dispatch:mr:{item.id}",
        payload={
            "case_id": str(case.id),
            "force_action": final_action,
            "manual_review_id": str(item.id),
            "assignee_override": str(override_uuid) if override_uuid else None,
        },
        next_attempt_at=now,
    )
    record_audit(
        db,
        "manual_review_resolved",
        actor_type="user",
        actor_id=user.get("username"),
        entity_type="manual_review_item",
        entity_id=str(item.id),
        details={
            **item.resolution,
            "manual_review_id": str(item.id),
        },
    )
    db.commit()
    add_flash(request, "Решение сохранено, обращение отправлено на исполнение")
    return RedirectResponse("/tracker/review?resolved=1", status_code=302)


@tracker_router.get("/cases", response_class=HTMLResponse)
def cases_list(
    request: Request,
    status: str | None = None,
    company_id: str | None = None,
    user: dict = Depends(require_roles("admin", "tracker", "manager")),
    db: Session = Depends(get_db),
):
    stmt = select(Case).order_by(Case.created_at.desc())
    if status:
        try:
            status_enum = CaseStatus(status)
        except ValueError:
            status_enum = None
        if status_enum is not None:
            stmt = stmt.where(Case.status == status_enum)
    company_uuid = _parse_uuid(company_id)
    if company_uuid is not None:
        stmt = stmt.where(Case.company_id == company_uuid)
    cases = list(db.scalars(stmt.limit(200)).all())
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    companies_by_id = {company.id: company for company in companies}
    categories, _ = _category_maps(db)
    category_by_id = {category.id: category for category in categories}
    rows = []
    for case in cases:
        category = category_by_id.get(case.category_id) if case.category_id else None
        rows.append(
            {
                "case": case,
                "company_name": companies_by_id[case.company_id].name
                if case.company_id in companies_by_id
                else "—",
                "category_name": category.name if category else "—",
                "message_class": case.message_class.value if case.message_class else "—",
                "status": case.status.value,
            }
        )
    return render(
        request,
        "cases.html",
        {
            "rows": rows,
            "companies": companies,
            "filters": {"status": status or "", "company_id": company_id or ""},
            "statuses": [status_item.value for status_item in CaseStatus],
        },
    )
