"""Обращения (cases), связи сообщений, AI-прогоны и очередь ручной проверки."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    CaseStatus,
    ManualReviewReason,
    ManualReviewStatus,
    MessageClass,
    RecommendedAction,
    Urgency,
    sa_enum,
)

if TYPE_CHECKING:
    from app.models.messaging import InboundMessage, RawEvent


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Case(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "cases"
    __table_args__ = (
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_cases_confidence_range",
        ),
        Index("ix_cases_company_id", "company_id"),
        Index("ix_cases_status", "status"),
        Index("ix_cases_bitrix_task_id", "bitrix_task_id"),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False
    )
    chat_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chats.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[CaseStatus] = mapped_column(
        sa_enum(CaseStatus, "case_status"), nullable=False, default=CaseStatus.new
    )
    message_class: Mapped[MessageClass | None] = mapped_column(
        sa_enum(MessageClass, "message_class"), nullable=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    subcategory_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subcategories.id", ondelete="SET NULL"), nullable=True
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    required_data: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    missing_data: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    urgency: Mapped[Urgency | None] = mapped_column(sa_enum(Urgency, "urgency"), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    recommended_action: Mapped[RecommendedAction | None] = mapped_column(
        sa_enum(RecommendedAction, "recommended_action"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    related_case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True
    )
    ai_output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    classifier_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bitrix_task_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True)
    grouping_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assignee_employee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True
    )
    first_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    transferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_action: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_sent_to_client_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    inbound_messages: Mapped[list[InboundMessage]] = relationship(back_populates="case")
    case_messages: Mapped[list[CaseMessage]] = relationship(back_populates="case")


class CaseMessage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "case_messages"

    case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cases.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inbound_messages.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )

    case: Mapped[Case] = relationship(back_populates="case_messages")


class AiRun(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "ai_runs"

    raw_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("raw_events.id", ondelete="SET NULL"), nullable=True
    )
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_payload_masked: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    response_raw: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    parsed_output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    validation_errors: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )

    raw_event: Mapped[RawEvent | None] = relationship()
    case: Mapped[Case | None] = relationship()


class ManualReviewItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "manual_review_items"

    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True
    )
    raw_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("raw_events.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[ManualReviewReason] = mapped_column(
        sa_enum(ManualReviewReason, "manual_review_reason"), nullable=False
    )
    status: Mapped[ManualReviewStatus] = mapped_column(
        sa_enum(ManualReviewStatus, "manual_review_status"),
        nullable=False,
        default=ManualReviewStatus.open,
    )
    proposed_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    resolution: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    case: Mapped[Case | None] = relationship()
    raw_event: Mapped[RawEvent | None] = relationship()
