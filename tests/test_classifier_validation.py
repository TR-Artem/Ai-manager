"""Тесты строгой валидации вывода классификатора."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.models import Case, Company
from app.models.enums import CaseStatus
from app.services.classifier.validator import validate_classification


def _base_output(company_id: uuid.UUID) -> dict:
    return {
        "message_class": "task",
        "company_id": str(company_id),
        "category": "realizaciya",
        "subcategory": "schet",
        "summary": "Клиент просит выставить счёт",
        "required_data": ["amount", "counterparty", "basis"],
        "missing_data": ["amount"],
        "urgency": "normal",
        "confidence": 0.93,
        "related_case_id": None,
        "recommended_action": "clarify_client",
        "reason": "Явная просьба выставить счёт, не хватает суммы",
    }


def _company(db: Session) -> Company:
    company = db.query(Company).filter(Company.slug == "romashka").one()
    return company


def _validate(db: Session, output: dict | str, company: Company | None = None):
    return validate_classification(
        output if isinstance(output, str) else json.dumps(output, ensure_ascii=False),
        db,
        company or _company(db),
    )


def test_valid_output_passes(seeded_db: Session) -> None:
    company = _company(seeded_db)
    result = _validate(seeded_db, _base_output(company.id), company)
    assert result.valid is True
    assert result.errors == []
    assert result.normalized is not None
    assert result.normalized["company_id"] == str(company.id)
    assert result.normalized["category"] == "realizaciya"
    assert result.normalized["subcategory"] == "schet"
    assert result.confidence == pytest.approx(0.93)


def test_valid_output_without_rule_allows_empty_data_lists(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output.update(
        {
            "message_class": "informational",
            "category": "prochee",
            "subcategory": "nestandartnye_obrashcheniya",
            "required_data": [],
            "missing_data": [],
            "recommended_action": "no_action",
        }
    )
    result = _validate(seeded_db, output, company)
    assert result.valid is True


def test_missing_field_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output.pop("summary")
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert result.errors


def test_extra_field_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["related_case"] = None
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("related_case" in error for error in result.errors)


def test_unknown_category_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["category"] = "unknown_category"
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("unknown_category" in error for error in result.errors)


def test_unknown_subcategory_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["subcategory"] = "unknown_subcategory"
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("unknown_subcategory" in error for error in result.errors)


def test_subcategory_from_another_category_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["subcategory"] = "platezh"
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("unknown_subcategory" in error for error in result.errors)


def test_foreign_company_id_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["company_id"] = str(uuid.uuid4())
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("company_id_mismatch" in error for error in result.errors)


def test_nonexistent_related_case_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["related_case_id"] = str(uuid.uuid4())
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("related_case_not_found" in error for error in result.errors)


def test_foreign_related_case_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    other_company = Company(name="ООО Другая", slug="other", is_active=True)
    seeded_db.add(other_company)
    seeded_db.flush()
    other_case = Case(
        company_id=other_company.id,
        status=CaseStatus.classified,
        first_message_at=datetime.now(UTC),
    )
    seeded_db.add(other_case)
    seeded_db.commit()

    output = _base_output(company.id)
    output["related_case_id"] = str(other_case.id)
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("related_case_company_mismatch" in error for error in result.errors)


def test_own_related_case_accepted(seeded_db: Session) -> None:
    company = _company(seeded_db)
    own_case = Case(
        company_id=company.id,
        status=CaseStatus.classified,
        first_message_at=datetime.now(UTC),
    )
    seeded_db.add(own_case)
    seeded_db.commit()
    output = _base_output(company.id)
    output["related_case_id"] = str(own_case.id)
    result = _validate(seeded_db, output, company)
    assert result.valid is True
    assert result.normalized is not None
    assert result.normalized["related_case_id"] == str(own_case.id)


@pytest.mark.parametrize(
    ("message_class", "recommended_action"),
    [
        ("task", "append_to_case"),
        ("task", "no_action"),
        ("clarification", "create_task"),
        ("claim", "create_task"),
        ("informational", "create_task"),
        ("ambiguous", "create_task"),
    ],
)
def test_action_must_match_class(
    seeded_db: Session, message_class: str, recommended_action: str
) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["message_class"] = message_class
    output["recommended_action"] = recommended_action
    if message_class in {"clarification", "claim", "informational", "ambiguous"}:
        output["category"] = "prochee"
        output["subcategory"] = "nestandartnye_obrashcheniya"
        output["required_data"] = []
        output["missing_data"] = []
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("action_mismatch" in error for error in result.errors)


@pytest.mark.parametrize("confidence", [-0.1, 1.1, True, "0.9", None])
def test_confidence_out_of_range_or_wrong_type_rejected(seeded_db: Session, confidence) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["confidence"] = confidence
    result = _validate(seeded_db, output, company)
    assert result.valid is False


def test_duplicates_in_lists_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["required_data"] = ["amount", "amount", "counterparty", "basis"]
    result = _validate(seeded_db, output, company)
    assert result.valid is False

    output = _base_output(company.id)
    output["missing_data"] = ["amount", "amount"]
    result = _validate(seeded_db, output, company)
    assert result.valid is False


def test_missing_data_must_be_subset_of_required(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["missing_data"] = ["amount", "unknown"]
    result = _validate(seeded_db, output, company)
    assert result.valid is False


def test_required_data_must_match_rule(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output["required_data"] = ["amount"]
    output["missing_data"] = []
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("required_data_mismatch" in error for error in result.errors)


def test_required_data_must_be_empty_without_rule(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    output.update(
        {
            "category": "prochee",
            "subcategory": "nestandartnye_obrashcheniya",
            "required_data": ["amount"],
            "missing_data": [],
        }
    )
    result = _validate(seeded_db, output, company)
    assert result.valid is False
    assert any("required_data_without_rule" in error for error in result.errors)


def test_invalid_json_rejected(seeded_db: Session) -> None:
    company = _company(seeded_db)
    result = _validate(seeded_db, "not a json", company)
    assert result.valid is False
    assert any("invalid_json" in error for error in result.errors)
    assert result.parsed is None


def test_base_output_is_not_mutated_by_validation(seeded_db: Session) -> None:
    company = _company(seeded_db)
    output = _base_output(company.id)
    snapshot = copy.deepcopy(output)
    _validate(seeded_db, output, company)
    assert output == snapshot
