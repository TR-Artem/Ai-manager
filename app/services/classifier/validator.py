"""Парсинг и бизнес-валидация вывода LLM-классификатора."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Case, Category, Company, Subcategory
from app.models.enums import MessageClass, RecommendedAction
from app.schemas.classifier import ClassificationResult
from app.services.classifier.context import find_required_data_rule

ALLOWED_ACTIONS: dict[str, set[str]] = {
    MessageClass.task.value: {
        RecommendedAction.create_task.value,
        RecommendedAction.clarify_client.value,
        RecommendedAction.escalate_human.value,
    },
    MessageClass.consultation.value: {
        RecommendedAction.create_task.value,
        RecommendedAction.clarify_client.value,
        RecommendedAction.escalate_human.value,
    },
    MessageClass.clarification.value: {
        RecommendedAction.append_to_case.value,
        RecommendedAction.escalate_human.value,
    },
    MessageClass.addition.value: {
        RecommendedAction.append_to_case.value,
        RecommendedAction.clarify_client.value,
        RecommendedAction.escalate_human.value,
    },
    MessageClass.claim.value: {RecommendedAction.escalate_human.value},
    MessageClass.informational.value: {RecommendedAction.no_action.value},
    MessageClass.ambiguous.value: {
        RecommendedAction.clarify_client.value,
        RecommendedAction.escalate_human.value,
    },
}


@dataclass
class ValidationResult:
    valid: bool
    normalized: dict[str, Any] | None = None
    parsed: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    confidence: float | None = None


def _extract_confidence(data: Any) -> float | None:
    if not isinstance(data, dict):
        return None
    value = data.get("confidence")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    if not math.isfinite(value) or value < 0 or value > 1:
        return None
    return value


def parse_raw_output(raw_output: str | dict[str, Any] | Any) -> tuple[Any, list[str]]:
    """Распарсить сырой вывод LLM. Возвращает (data, errors)."""
    if isinstance(raw_output, str):
        try:
            return json.loads(raw_output), []
        except (json.JSONDecodeError, TypeError) as exc:
            return None, [f"invalid_json: {exc}"]
    return raw_output, []


def validate_classification(
    raw_output: str | dict[str, Any] | Any,
    db: Session,
    company: Company,
) -> ValidationResult:
    """Провалидировать вывод LLM по схеме и бизнес-правилам."""
    data, parse_errors = parse_raw_output(raw_output)
    if parse_errors:
        return ValidationResult(valid=False, parsed=None, errors=parse_errors, confidence=None)
    if not isinstance(data, dict):
        return ValidationResult(
            valid=False,
            parsed=None,
            errors=["output_not_object: ожидается JSON-объект"],
            confidence=None,
        )

    confidence = _extract_confidence(data)
    try:
        model = ClassificationResult.model_validate(data)
    except ValidationError as exc:
        errors = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", ())) or "output"
            errors.append(f"{location}: {error.get('msg')}")
        return ValidationResult(
            valid=False,
            parsed=data,
            errors=errors,
            confidence=confidence,
        )

    errors = []
    category = db.scalar(
        select(Category).where(
            Category.code == model.category,
            Category.is_active.is_(True),
        )
    )
    subcategory = None
    if category is None:
        errors.append(f"unknown_category: категория {model.category!r} не найдена или неактивна")
    else:
        subcategory = db.scalar(
            select(Subcategory).where(
                Subcategory.category_id == category.id,
                Subcategory.code == model.subcategory,
                Subcategory.is_active.is_(True),
            )
        )
        if subcategory is None:
            errors.append(
                f"unknown_subcategory: подкатегория {model.subcategory!r} "
                f"не найдена в категории {model.category!r}"
            )

    if model.company_id != str(company.id):
        errors.append("company_id_mismatch: company_id не совпадает с компанией чата")

    if model.related_case_id is not None:
        related_case = db.get(Case, model.related_case_id)
        if related_case is None:
            errors.append(
                f"related_case_not_found: обращение {model.related_case_id} не существует"
            )
        elif related_case.company_id != company.id:
            errors.append(
                "related_case_company_mismatch: связанное обращение принадлежит другой компании"
            )

    allowed = ALLOWED_ACTIONS.get(model.message_class.value, set())
    if model.recommended_action.value not in allowed:
        errors.append(
            f"action_mismatch: действие {model.recommended_action.value!r} "
            f"недопустимо для класса {model.message_class.value!r}"
        )

    if not set(model.missing_data).issubset(set(model.required_data)):
        errors.append(
            "missing_data_not_subset: missing_data должен быть подмножеством required_data"
        )

    if category is not None and subcategory is not None:
        rule = find_required_data_rule(db, company.id, category.id, subcategory.id)
        if rule is None:
            if model.required_data or model.missing_data:
                errors.append(
                    "required_data_without_rule: для категории нет правила, "
                    "required_data и missing_data должны быть пустыми"
                )
        else:
            expected = set(rule.required_data or [])
            actual = set(model.required_data)
            if actual != expected:
                errors.append(
                    "required_data_mismatch: required_data должен совпадать с правилом "
                    f"{sorted(expected)}, получено {sorted(actual)}"
                )

    if errors:
        return ValidationResult(
            valid=False,
            parsed=data,
            errors=errors,
            confidence=confidence,
        )

    normalized = {
        "message_class": model.message_class.value,
        "company_id": model.company_id,
        "category": model.category,
        "subcategory": model.subcategory,
        "summary": model.summary,
        "required_data": list(model.required_data),
        "missing_data": list(model.missing_data),
        "urgency": model.urgency.value,
        "confidence": float(model.confidence),
        "related_case_id": str(model.related_case_id) if model.related_case_id else None,
        "recommended_action": model.recommended_action.value,
        "reason": model.reason,
    }
    return ValidationResult(
        valid=True,
        normalized=normalized,
        parsed=data,
        errors=[],
        confidence=float(model.confidence),
    )
