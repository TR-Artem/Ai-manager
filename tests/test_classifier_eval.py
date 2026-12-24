"""Тест оценки stub-классификатора на синтетической выборке."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.scripts.evaluate_classifier import evaluate_samples


def test_stub_classifier_accuracy_on_fixture(seeded_db: Session) -> None:
    report = evaluate_samples(seeded_db, mode="stub")
    assert report["total"] >= 35
    assert report["provider"] == "stub"
    accuracy = report["accuracy"]
    assert accuracy["message_class"] >= 0.90
    assert accuracy["category"] >= 0.90
    assert accuracy["subcategory"] >= 0.90
    assert accuracy["recommended_action"] >= 0.90
    assert report["missing_required_accuracy"] == 1.0
    assert report["errors"] == []
    calibration = report["calibration"]
    assert set(calibration) == {"<0.70", "0.70-0.90", ">=0.90"}
    assert sum(bucket["count"] for bucket in calibration.values()) == report["total"]
    assert set(report["confusion_matrices"]) == {
        "message_class",
        "category",
        "subcategory",
        "recommended_action",
    }
