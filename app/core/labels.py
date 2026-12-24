"""Человекочитаемые подписи кодов ``required_data`` и статусов Битрикс24."""

from __future__ import annotations

from collections.abc import Iterable

REQUIRED_DATA_LABELS: dict[str, str] = {
    "amount": "сумма",
    "counterparty": "контрагент",
    "basis": "основание",
}

BITRIX_STATUS_LABELS: dict[int, str] = {
    2: "новая",
    3: "в работе",
    4: "ожидает проверки",
    5: "выполнена",
    6: "отложена",
}


def label_required_data(code: str) -> str:
    """Подпись кода обязательных данных; неизвестный код возвращается как есть."""
    return REQUIRED_DATA_LABELS.get(code, code)


def label_required_data_list(codes: Iterable[str]) -> list[str]:
    return [label_required_data(str(code)) for code in codes]


def bitrix_status_label(status_code: int | str | None) -> str:
    """Подтверждённая подпись статуса задачи Битрикс24 по числовому коду."""
    try:
        code = int(status_code) if status_code is not None else 0
    except (TypeError, ValueError):
        return f"статус {status_code}"
    return BITRIX_STATUS_LABELS.get(code, f"статус {code}")
