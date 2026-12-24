"""Тесты маскирования чувствительных данных перед отправкой в LLM."""

from __future__ import annotations

import pytest

from app.services.classifier.masking import (
    MASKED_ACCOUNT,
    MASKED_CARD,
    MASKED_PASSPORT,
    MASKED_PHONE,
    MASKED_SNILS,
    mask_context,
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


def _sample_context() -> dict:
    company_id = "00000000-0000-0000-0000-1234567890ab"
    related_case_id = "11111111-2222-3333-4444-555555555555"
    return {
        "company": {"id": company_id, "name": "ООО Ромашка", "slug": "romashka"},
        "chat": {"id": "chat-uuid", "channel": "telegram", "external_chat_id": "tg-1"},
        "categories": [
            {
                "code": "realizaciya",
                "name": "Реализация",
                "subcategories": [{"code": "schet", "name": "Счет", "required_data": ["amount"]}],
            }
        ],
        "current_message": {
            "message_id": "msg-3753166851",
            "author": {"id": "client-3753166851", "name": "Иван"},
            "timestamp": "2026-01-01T12:00:00+00:00",
            "text": (
                "Счёт 40817810099910004312, карта 4111 1111 1111 1111, "
                "тел +7 999 123-45-67, паспорт 4510 123456, СНИЛС 112-233-445 95"
            ),
            "quote": {
                "message_id": "msg-3753166851",
                "id": "quote-3753166851",
                "text": "Цитата с телефоном +7 999 123-45-67",
            },
            "attachments": [],
        },
        "current_messages": [
            {
                "message_id": "msg-3753166851",
                "author": {"id": "client-3753166851", "name": "Иван"},
                "timestamp": "2026-01-01T12:00:00+00:00",
                "text": "Счёт 40817810099910004312",
                "quote": {"message_id": "msg-3753166851", "text": "паспорт 4510 123456"},
                "attachments": [],
            }
        ],
        "recent_messages": [
            {
                "direction": "inbound",
                "author": "Иван",
                "text": "СНИЛС 112-233-445 95",
                "quote": None,
            }
        ],
        "related_cases": [
            {
                "id": related_case_id,
                "summary": "Клиент просит счёт, телефон 8-999-123-45-67",
                "status": "transferred_to_crm",
                "category": "realizaciya",
            }
        ],
        "awaiting_case": {
            "id": "33333333-4444-5555-6666-777777777777",
            "summary": "Уточнение по счёту 40817810099910004312",
            "status": "awaiting_clarification",
            "category": "realizaciya",
            "subcategory": "schet",
            "required_data": ["amount", "counterparty"],
            "missing_data": ["amount"],
            "urgency": "normal",
            "confidence": 0.9,
            "recommended_action": "clarify_client",
            "messages": [
                {
                    "message_id": "msg-3753166851",
                    "author": "Иван",
                    "timestamp": "2026-01-01T12:00:00+00:00",
                    "text": "Договор 4510 123456",
                }
            ],
        },
        "available_actions": ["create_task"],
        "available_statuses": ["classified"],
        "message_classes": ["task"],
    }


def test_mask_context_preserves_identifiers_and_codes() -> None:
    context = _sample_context()
    masked = mask_context(context)

    # Технические идентификаторы и коды не замаскированы (в т.ч. цифровые серии).
    assert masked["company"]["id"] == context["company"]["id"]
    assert masked["company"]["id"] == "00000000-0000-0000-0000-1234567890ab"
    assert masked["current_message"]["message_id"] == "msg-3753166851"
    assert masked["current_message"]["author"]["id"] == "client-3753166851"
    assert masked["current_message"]["quote"]["message_id"] == "msg-3753166851"
    assert masked["current_message"]["quote"]["id"] == "quote-3753166851"
    assert masked["current_messages"][0]["message_id"] == "msg-3753166851"
    assert masked["current_messages"][0]["quote"]["message_id"] == "msg-3753166851"
    assert masked["related_cases"][0]["id"] == context["related_cases"][0]["id"]
    assert masked["related_cases"][0]["status"] == "transferred_to_crm"
    assert masked["related_cases"][0]["category"] == "realizaciya"
    assert masked["awaiting_case"]["id"] == context["awaiting_case"]["id"]
    assert masked["awaiting_case"]["required_data"] == ["amount", "counterparty"]
    assert masked["awaiting_case"]["missing_data"] == ["amount"]
    assert masked["awaiting_case"]["messages"][0]["message_id"] == "msg-3753166851"
    assert masked["categories"][0]["subcategories"][0]["code"] == "schet"
    assert masked["current_message"]["timestamp"] == "2026-01-01T12:00:00+00:00"


def test_mask_context_masks_free_text_only() -> None:
    context = _sample_context()
    masked = mask_context(context)

    text = masked["current_message"]["text"]
    assert MASKED_ACCOUNT in text
    assert MASKED_CARD in text
    assert MASKED_PHONE in text
    assert MASKED_PASSPORT in text
    assert MASKED_SNILS in text
    for raw in (
        "40817810099910004312",
        "4111 1111 1111 1111",
        "999 123-45-67",
        "4510 123456",
        "112-233-445",
    ):
        assert raw not in text

    assert masked["current_message"]["quote"]["text"] == f"Цитата с телефоном {MASKED_PHONE}"
    assert masked["current_messages"][0]["text"] == f"Счёт {MASKED_ACCOUNT}"
    assert masked["current_messages"][0]["quote"]["text"] == f"паспорт {MASKED_PASSPORT}"
    assert masked["recent_messages"][0]["text"] == f"СНИЛС {MASKED_SNILS}"
    assert masked["related_cases"][0]["summary"] == (f"Клиент просит счёт, телефон {MASKED_PHONE}")
    assert masked["awaiting_case"]["summary"] == f"Уточнение по счёту {MASKED_ACCOUNT}"
    assert masked["awaiting_case"]["messages"][0]["text"] == f"Договор {MASKED_PASSPORT}"

    # Исходный контекст не изменён.
    assert "40817810099910004312" in context["current_message"]["text"]
    assert "+7 999 123-45-67" in context["current_message"]["quote"]["text"]
