"""Маскирование персональных и платёжных данных перед отправкой в LLM.

Исходные сообщения в БД не изменяются: маскируется только копия контекста,
которая уходит в LLM и сохраняется в ``ai_runs.request_payload_masked``.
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
