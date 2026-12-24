"""Pydantic-схема строгого JSON-вывода классификатора и JSON Schema для LLM."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import MessageClass, RecommendedAction, Urgency

CLASSIFICATION_FIELDS = (
    "message_class",
    "company_id",
    "category",
    "subcategory",
    "summary",
    "required_data",
    "missing_data",
    "urgency",
    "confidence",
    "related_case_id",
    "recommended_action",
    "reason",
)


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Строка не должна быть пустой")
    return value


def _unique_strings(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise ValueError("Список не должен содержать дублей")
    return value


class ClassificationResult(BaseModel):
    """Строгий контракт вывода LLM (12 полей ТЗ)."""

    model_config = ConfigDict(extra="forbid")

    message_class: MessageClass
    company_id: str
    category: str
    subcategory: str
    summary: str
    required_data: list[str]
    missing_data: list[str]
    urgency: Urgency
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    related_case_id: uuid.UUID | None
    recommended_action: RecommendedAction
    reason: str

    @field_validator("company_id", "category", "subcategory", "summary", "reason")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        return _non_blank(value)

    @field_validator("confidence", mode="before")
    @classmethod
    def _reject_bool_confidence(cls, value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("confidence должен быть числом, а не bool/строкой")
        return value

    @field_validator("required_data", "missing_data", mode="before")
    @classmethod
    def _require_list(cls, value: Any) -> Any:
        if not isinstance(value, list):
            raise ValueError("Ожидается список строк")
        return value

    @field_validator("required_data", "missing_data")
    @classmethod
    def _validate_string_lists(cls, value: list[str]) -> list[str]:
        if any(not isinstance(item, str) for item in value):
            raise ValueError("Элементы списка должны быть строками")
        return _unique_strings(value)

    @model_validator(mode="after")
    def _validate_missing_subset(self) -> ClassificationResult:
        if not set(self.missing_data).issubset(set(self.required_data)):
            raise ValueError("missing_data должен быть подмножеством required_data")
        return self


class BundleClassificationItem(ClassificationResult):
    """Один элемент пакетной классификации: 12 полей + source_message_ids."""

    source_message_ids: list[str]

    @field_validator("source_message_ids", mode="before")
    @classmethod
    def _require_source_list(cls, value: Any) -> Any:
        if not isinstance(value, list) or not value:
            raise ValueError("source_message_ids должен быть непустым списком")
        return value

    @field_validator("source_message_ids")
    @classmethod
    def _validate_source_ids(cls, value: list[str]) -> list[str]:
        if any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError("source_message_ids должен содержать непустые строки")
        return _unique_strings(value)


class BundleClassificationResult(BaseModel):
    """Строгая обёртка пакетной классификации: ``{"requests": [...]}``."""

    model_config = ConfigDict(extra="forbid")

    requests: list[BundleClassificationItem] = Field(min_length=1)


def _classification_properties() -> dict[str, Any]:
    return {
        "message_class": {
            "type": "string",
            "enum": [item.value for item in MessageClass],
        },
        "company_id": {"type": "string"},
        "category": {"type": "string"},
        "subcategory": {"type": "string"},
        "summary": {"type": "string"},
        "required_data": {"type": "array", "items": {"type": "string"}},
        "missing_data": {"type": "array", "items": {"type": "string"}},
        "urgency": {"type": "string", "enum": [item.value for item in Urgency]},
        "confidence": {"type": "number"},
        "related_case_id": {"type": ["string", "null"]},
        "recommended_action": {
            "type": "string",
            "enum": [item.value for item in RecommendedAction],
        },
        "reason": {"type": "string"},
    }


def classification_json_schema() -> dict[str, Any]:
    """JSON Schema для OpenAI-compatible ``response_format`` (strict)."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(CLASSIFICATION_FIELDS),
        "properties": _classification_properties(),
    }


def bundle_classification_json_schema() -> dict[str, Any]:
    """JSON Schema пакетной классификации ``{"requests": [...]}``."""
    item_properties = {
        **_classification_properties(),
        "source_message_ids": {"type": "array", "items": {"type": "string"}},
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["requests"],
        "properties": {
            "requests": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [*CLASSIFICATION_FIELDS, "source_message_ids"],
                    "properties": item_properties,
                },
            }
        },
    }
