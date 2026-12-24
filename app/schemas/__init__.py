"""Пакет схем Pydantic."""

from app.schemas.common import ErrorDetail, ErrorResponse
from app.schemas.webhook import WazzupEvent

__all__ = ["ErrorDetail", "ErrorResponse", "WazzupEvent"]
