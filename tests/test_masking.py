"""Тесты маскирования чувствительных данных перед отправкой в LLM."""

from __future__ import annotations

import pytest

from app.services.classifier.masking import (
    MASKED_ACCOUNT,
    MASKED_CARD,
    MASKED_PASSPORT,
    MASKED_PHONE,
    MASKED_SNILS,
    mask_payload,
    mask_text,
)


@pytest.mark.parametrize(
    "account",
    ["40817810099910004312", "40702810900000012345"],
)
def test_bank_account_masked(account: str) -> None:
    masked = mask_text(f"Счёт {account} для оплаты")
    assert masked == f"Счёт {MASKED_ACCOUNT} для оплаты"
    assert account not in masked


@pytest.mark.parametrize(
    "card",
    [
        "4111111111111111",
        "4111 1111 1111 1111",
        "4111-1111-1111-1111",
        "6011 0000 0000 0000 000",
    ],
)
def test_card_masked(card: str) -> None:
    masked = mask_text(f"Карта {card} клиента")
    assert masked == f"Карта {MASKED_CARD} клиента"
    assert card not in masked


@pytest.mark.parametrize(
    "phone",
    [
        "+7 (999) 123-45-67",
        "8-999-123-45-67",
        "+79991234567",
        "89991234567",
        "7 999 123 45 67",
    ],
)
def test_phone_masked(phone: str) -> None:
    masked = mask_text(f"Телефон: {phone}, звоните")
    assert masked == f"Телефон: {MASKED_PHONE}, звоните"


@pytest.mark.parametrize(
    "snils",
    ["112-233-445 95", "112 233 445 95", "112-233-445-95"],
)
def test_snils_masked(snils: str) -> None:
    masked = mask_text(f"СНИЛС {snils} сотрудника")
    assert masked == f"СНИЛС {MASKED_SNILS} сотрудника"


@pytest.mark.parametrize(
    "passport",
    ["4510 123456", "4510123456", "45 10 123456"],
)
def test_passport_masked(passport: str) -> None:
    masked = mask_text(f"паспорт {passport} выдан")
    assert masked == f"паспорт {MASKED_PASSPORT} выдан"


def test_mixed_text_masks_all_sensitive_values() -> None:
    text = (
        "Счёт 40817810099910004312, карта 4111 1111 1111 1111, "
        "тел +7 999 123-45-67, СНИЛС 112-233-445 95, паспорт 4510 123456"
    )
    masked = mask_text(text)
    assert MASKED_ACCOUNT in masked
    assert MASKED_CARD in masked
    assert MASKED_PHONE in masked
    assert MASKED_SNILS in masked
    assert MASKED_PASSPORT in masked
    for digits in (
        "40817810099910004312",
        "4111 1111 1111 1111",
        "999 123-45-67",
        "112-233-445",
        "4510 123456",
    ):
        assert digits not in masked


def test_plain_text_unchanged() -> None:
    text = "Договор №12 на сумму 50000 рублей, выставите счёт"
    assert mask_text(text) == text
    assert mask_text("") == ""


def test_mask_payload_recursive_without_mutation() -> None:
    original = {
        "text": "Карта 4111 1111 1111 1111",
        "nested": [
            {"phone": "+7 999 123-45-67", "count": 3},
            "ordinary text",
        ],
    }
    masked = mask_payload(original)
    assert masked["text"] == f"Карта {MASKED_CARD}"
    assert masked["nested"][0]["phone"] == MASKED_PHONE
    assert masked["nested"][0]["count"] == 3
    assert masked["nested"][1] == "ordinary text"
    assert original["text"] == "Карта 4111 1111 1111 1111"
    assert original["nested"][0]["phone"] == "+7 999 123-45-67"
