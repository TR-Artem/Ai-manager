"""Оценка и калибровка классификатора на синтетической выборке.

Запуск: ``python -m app.scripts.evaluate_classifier --mode stub|real``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.db.session import SessionLocal
from app.models import Company
from app.services.classifier.context import build_context_from_text
from app.services.classifier.llm import (
    ClassifierLLM,
    LLMPermanentError,
    StubLLM,
    get_classifier_llm,
)
from app.services.classifier.masking import mask_context
from app.services.classifier.prompts import SYSTEM_PROMPT
from app.services.classifier.validator import validate_classification

FIELDS = ("message_class", "category", "subcategory", "recommended_action")


def _default_samples_path() -> Path:
    candidates = [
        Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "classification_samples.jsonl",
        Path.cwd() / "tests" / "fixtures" / "classification_samples.jsonl",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


DEFAULT_SAMPLES_PATH = _default_samples_path()


def load_samples(samples_path: Path | None = None) -> list[dict[str, Any]]:
    path = samples_path or DEFAULT_SAMPLES_PATH
    samples: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            samples.append(json.loads(line))
    return samples


def _confidence_bucket(confidence: float | None) -> str:
    if confidence is None:
        return "unknown"
    if confidence < 0.70:
        return "<0.70"
    if confidence < 0.90:
        return "0.70-0.90"
    return ">=0.90"


def _adapter_for_mode(mode: str) -> ClassifierLLM:
    if mode == "stub":
        return StubLLM()
    if mode == "real":
        if not settings.LLM_API_KEY.strip():
            raise LLMPermanentError(
                "LLM_API_KEY не задан: для --mode real укажите LLM_API_KEY и LLM_MODEL в окружении"
            )
        if not settings.LLM_MODEL.strip():
            raise LLMPermanentError(
                "LLM_MODEL не задан: для --mode real укажите модель LLM_MODEL в окружении"
            )
        real_settings: Settings = settings.model_copy(update={"LLM_MODE": "real"})
        return get_classifier_llm(real_settings)
    raise ValueError(f"Неизвестный режим: {mode}")


def evaluate_samples(
    db: Session,
    *,
    mode: str = "stub",
    samples_path: Path | None = None,
    adapter: ClassifierLLM | None = None,
) -> dict[str, Any]:
    """Выполнить классификацию выборки через БД-справочники и вернуть отчёт."""
    samples = load_samples(samples_path)
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    if company is None:
        raise RuntimeError(
            "Демо-компания romashka не найдена в БД; выполните python -m app.db.seed"
        )
    llm = adapter or _adapter_for_mode(mode)

    confusion: dict[str, dict[str, dict[str, int]]] = {
        field: defaultdict(lambda: defaultdict(int)) for field in FIELDS
    }
    correct = dict.fromkeys(FIELDS, 0)
    calibration: dict[str, dict[str, Any]] = {
        "<0.70": {"count": 0, "correct": 0},
        "0.70-0.90": {"count": 0, "correct": 0},
        ">=0.90": {"count": 0, "correct": 0},
    }
    missing_total = 0
    missing_correct = 0
    errors: list[dict[str, Any]] = []
    total = len(samples)

    for sample in samples:
        expected = sample["expected"]
        text = sample["text"]
        context = build_context_from_text(db, company, text)
        masked_context = mask_context(context)
        response = llm.classify(
            {"system": SYSTEM_PROMPT, "context": masked_context, "validation_errors": None}
        )
        validation = validate_classification(response.text, db, company)
        if validation.valid and validation.normalized is not None:
            predicted = validation.normalized
        else:
            parsed = validation.parsed if isinstance(validation.parsed, dict) else {}
            predicted = {
                field: parsed.get(field) if isinstance(parsed.get(field), str) else "__invalid__"
                for field in FIELDS
            }
            predicted["confidence"] = validation.confidence
            predicted["missing_data"] = parsed.get("missing_data")

        mismatch_fields = [field for field in FIELDS if predicted.get(field) != expected.get(field)]
        for field in FIELDS:
            expected_value = str(expected.get(field))
            predicted_value = str(predicted.get(field))
            confusion[field][expected_value][predicted_value] += 1
            if predicted_value == expected_value:
                correct[field] += 1

        confidence = predicted.get("confidence")
        if not isinstance(confidence, int | float) or isinstance(confidence, bool):
            confidence = None
        bucket = _confidence_bucket(confidence)
        if bucket in calibration:
            calibration[bucket]["count"] += 1
            if not mismatch_fields:
                calibration[bucket]["correct"] += 1

        if "missing_required" in expected:
            missing_total += 1
            predicted_missing = bool(predicted.get("missing_data"))
            if predicted_missing == bool(expected["missing_required"]):
                missing_correct += 1

        if mismatch_fields:
            errors.append(
                {
                    "id": sample.get("id"),
                    "text": text,
                    "mismatch_fields": mismatch_fields,
                    "expected": {field: expected.get(field) for field in FIELDS},
                    "predicted": {field: predicted.get(field) for field in FIELDS},
                    "confidence": confidence,
                }
            )

    accuracy = {field: (correct[field] / total if total else 0.0) for field in FIELDS}
    confusion_out = {
        field: {
            expected_value: dict(predicted_values)
            for expected_value, predicted_values in field_matrix.items()
        }
        for field, field_matrix in confusion.items()
    }
    calibration_out = {}
    for bucket, data in calibration.items():
        count = data["count"]
        calibration_out[bucket] = {
            "count": count,
            "correct": data["correct"],
            "accuracy": (data["correct"] / count) if count else None,
        }

    return {
        "mode": mode,
        "provider": llm.provider,
        "model": llm.model,
        "total": total,
        "accuracy": accuracy,
        "missing_required_accuracy": ((missing_correct / missing_total) if missing_total else None),
        "confusion_matrices": confusion_out,
        "calibration": calibration_out,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Оценка классификатора на выборке")
    parser.add_argument("--mode", choices=["stub", "real"], default="stub")
    parser.add_argument("--samples", type=Path, default=DEFAULT_SAMPLES_PATH)
    args = parser.parse_args(argv)

    try:
        _adapter_for_mode(args.mode)
    except LLMPermanentError as exc:
        print(f"Ошибка конфигурации LLM: {exc}", file=sys.stderr)
        return 1

    try:
        with SessionLocal() as db:
            report = evaluate_samples(db, mode=args.mode, samples_path=args.samples)
    except LLMPermanentError as exc:
        print(f"Ошибка конфигурации LLM: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.mode == "stub":
        accuracy = report["accuracy"]
        if accuracy["message_class"] < 0.90 or accuracy["category"] < 0.90:
            print(
                "Ошибка: stub-классификатор не достиг accuracy >= 0.90 по классу и категории",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
