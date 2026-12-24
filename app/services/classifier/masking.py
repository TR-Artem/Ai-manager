"""Маскирование персональных и платёжных данных перед отправкой в LLM.

Исходные сообщения в БД не изменяются: маскируется только копия контекста,
которая уходит в LLM и сохраняется в ``ai_runs.request_payload_masked``.

``mask_text``/``mask_payload`` — общие хелперы для свободного текста.
``mask_context`` вызывается классификатором и маскирует только текстовые поля
контекста (текст сообщений, цитаты, summary), не затрагивая технические
идентификаторы (UUID компаний/кейсов, ``message_id``, коды категорий и т.п.).
"""

from __future__ import annotations

import re
from typing import Any

MASKED_ACCOUNT = "[MASKED_ACCOUNT]"
MASKED_CARD = "[MASKED_CARD]"
MASKED_SNILS = "[MASKED_SNILS]"
MASKED_PASSPORT = "[MASKED_PASSPORT]"
MASKED_PHONE = "[MASKED_PHONE]"

# 20-значный банковский счёт.
ACCOUNT_RE = re.compile(r"(?<!\d)\d{20}(?!\d)")
# Карта: 16–19 цифр, допустимы пробелы/дефисы между цифрами.
CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")
# Телефон в российском формате: +7/8 с разделителями или без.
PHONE_RE = re.compile(
    r"(?<![\d+])(?:\+7|7|8)[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)"
)
# Паспорт: серия 4 цифры + номер 6 цифр (пробелы/без пробелов).
PASSPORT_RE = re.compile(r"(?<!\d)\d{2}\s?\d{2}\s?\d{6}(?!\d)")
# СНИЛС: 123-456-789 00 (обязательны разделители, чтобы не путать с телефоном).
SNILS_RE = re.compile(r"(?<!\d)\d{3}[- ]\d{3}[- ]\d{3}[ -]\d{2}(?!\d)")

# Ключи цитаты, в которых может быть свободный текст; id/идентификаторы не трогаем.
QUOTE_TEXT_KEYS = frozenset(
    {
        "text",
        "content",
        "body",
        "caption",
        "message",
        "title",
        "preview",
        "comment",
        "quote",
    }
)


def mask_text(text: str) -> str:
    """Заменить чувствительные данные в строке на маркеры."""
    if not text:
        return text
    result = ACCOUNT_RE.sub(MASKED_ACCOUNT, text)
    result = CARD_RE.sub(MASKED_CARD, result)
    result = PHONE_RE.sub(MASKED_PHONE, result)
    result = PASSPORT_RE.sub(MASKED_PASSPORT, result)
    result = SNILS_RE.sub(MASKED_SNILS, result)
    return result


def mask_payload(value: Any) -> Any:
    """Рекурсивно замаскировать все строки в JSON-подобной структуре."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask_payload(item) for item in value]
    if isinstance(value, tuple):
        return [mask_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: mask_payload(item) for key, item in value.items()}
    return value


def _mask_quote_value(value: Any, *, key: str | None = None) -> Any:
    """Замаскировать только текстовые поля цитаты, сохранив её идентификаторы."""
    if isinstance(value, str):
        return mask_text(value) if key is None or key in QUOTE_TEXT_KEYS else value
    if isinstance(value, list):
        return [_mask_quote_value(item) for item in value]
    if isinstance(value, dict):
        return {
            item_key: _mask_quote_value(item, key=str(item_key)) for item_key, item in value.items()
        }
    return value


def _mask_message(message: Any) -> Any:
    if not isinstance(message, dict):
        return message
    result = dict(message)
    text = result.get("text")
    if isinstance(text, str):
        result["text"] = mask_text(text)
    if "quote" in result:
        result["quote"] = _mask_quote_value(result["quote"])
    return result


def _mask_named_text_fields(item: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    result = dict(item)
    for key in keys:
        value = result.get(key)
        if isinstance(value, str):
            result[key] = mask_text(value)
    return result


def mask_context(context: dict[str, Any]) -> dict[str, Any]:
    """Замаскировать свободный текст в контексте классификатора.

    Идентификаторы (``company.id``, ``message_id``, ``related_case_id``,
    ``quote.message_id``, ``source_message_ids`` и т.п.), коды категорий,
    enum-значения, ``required_data``/``missing_data`` и таймстемпы не изменяются.
    """
    if not isinstance(context, dict):
        return mask_payload(context)

    masked = dict(context)

    if isinstance(masked.get("current_message"), dict):
        masked["current_message"] = _mask_message(masked["current_message"])
    for key in ("current_messages", "recent_messages"):
        value = masked.get(key)
        if isinstance(value, list):
            masked[key] = [_mask_message(item) for item in value]

    awaiting = masked.get("awaiting_case")
    if isinstance(awaiting, dict):
        updated = _mask_named_text_fields(awaiting, ("summary", "reason"))
        messages = updated.get("messages")
        if isinstance(messages, list):
            updated["messages"] = [_mask_message(item) for item in messages]
        masked["awaiting_case"] = updated

    related_cases = masked.get("related_cases")
    if isinstance(related_cases, list):
        masked["related_cases"] = [
            _mask_named_text_fields(item, ("summary", "reason")) if isinstance(item, dict) else item
            for item in related_cases
        ]

    masked = _mask_named_text_fields(masked, ("summary", "reason"))
    return masked
