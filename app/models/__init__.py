"""Модели SQLAlchemy. Импорт регистрирует все таблицы в Base.metadata."""

from app.models.case import AiRun, Case, CaseMessage, ManualReviewItem
from app.models.company import Chat, Company
from app.models.directory import Category, Department, Employee, RoutingRule, Subcategory
from app.models.messaging import (
    InboundMessage,
    MessageTemplate,
    OutboundMessage,
    OutboxMessage,
    RawEvent,
)
from app.models.notification import Notification
from app.models.system import AuditLog, SystemSetting
from app.models.user import AppUser

__all__ = [
    "AiRun",
    "AppUser",
    "AuditLog",
    "Case",
    "CaseMessage",
    "Category",
    "Chat",
    "Company",
    "Department",
    "Employee",
    "InboundMessage",
    "ManualReviewItem",
    "MessageTemplate",
    "Notification",
    "OutboundMessage",
    "OutboxMessage",
    "RawEvent",
    "RoutingRule",
    "Subcategory",
    "SystemSetting",
]
