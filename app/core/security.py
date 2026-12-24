"""Безопасность веб-интерфейса: PBKDF2-хэширование паролей и CSRF-токены.

Формат хэша: ``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>``.
Пароли и хэши никогда не логируются.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 260_000
SALT_BYTES = 16


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Захэшировать пароль PBKDF2-HMAC-SHA256 со случайной солью."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, password_hash: str | None) -> bool:
    """Проверить пароль по сохранённому хэшу (constant-time сравнение)."""
    if not password or not password_hash:
        return False
    try:
        algorithm, iterations_raw, salt_hex, digest_hex = password_hash.split("$")
        if algorithm != PBKDF2_ALGORITHM:
            return False
        iterations = int(iterations_raw)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, AttributeError):
        return False
    if iterations <= 0:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


def generate_csrf_token() -> str:
    """Сгенерировать случайный CSRF-токен для сессии."""
    return secrets.token_urlsafe(32)
