"""Сообщения, события и исходящие очереди."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    Channel,
    EventStatus,
    MessageDirection,
    OutboxStatus,
    sa_enum,
)

if TYPE_CHECKING:
    from app.models.case import Case


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MessageTemplate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "message_templates"

    code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    channel: Mapped[Channel | None] = mapped_column(sa_enum(Channel, "channel"), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class RawEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "raw_events"
    __table_args__ = (
        Index("ix_raw_events_status", "status"),
        Index("ix_raw_events_channel", "channel"),
        Index("ix_raw_events_received_at", "received_at"),
    )

    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    channel: Mapped[Channel | None] = mapped_column(sa_enum(Channel, "channel"), nullable=True)
    external_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_chat_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[EventStatus] = mapped_column(
        sa_enum(EventStatus, "event_status"),
        nullable=False,
        default=EventStatus.received,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InboundMessage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "inbound_messages"
    __table_args__ = (
        UniqueConstraint(
            "channel",
            "external_chat_id",
            "external_message_id",
            name="uq_inbound_messages_channel_chat_message",
        ),
        Index("ix_inbound_messages_case_id", "case_id"),
        Index("ix_inbound_messages_external_chat_id", "external_chat_id"),
        Index(
            "ix_inbound_messages_external_chat_id_processing_status",
            "external_chat_id",
            "processing_status",
        ),
    )

    raw_event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("raw_events.id", ondelete="CASCADE"), nullable=False
    )
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True
    )
    channel: Mapped[Channel] = mapped_column(sa_enum(Channel, "channel"), nullable=False)
    external_chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    author_external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    direction: Mapped[MessageDirection] = mapped_column(
        sa_enum(MessageDirection, "message_direction"),
        nullable=False,
        default=MessageDirection.inbound,
    )
    message_type: Mapped[str] = mapped_column(String(32), nullable=False, default="text")
    processing_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    attachments: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )

    raw_event: Mapped[RawEvent] = relationship()
    case: Mapped[Case | None] = relationship(back_populates="inbound_messages")


class OutboundMessage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "outbound_messages"

    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True
    )
    channel: Mapped[Channel] = mapped_column(sa_enum(Channel, "channel"), nullable=False)
    external_chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    message_type: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    external_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )

    case: Mapped[Case | None] = relationship()


class OutboxMessage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "outbox_messages"
    __table_args__ = (
        Index("ix_outbox_messages_status_next_attempt_at", "status", "next_attempt_at"),
    )

    topic: Mapped[str] = mapped_column(String(255), nullable=False)
    aggregate_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    aggregate_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[OutboxStatus] = mapped_column(
        sa_enum(OutboxStatus, "outbox_status"),
        nullable=False,
        default=OutboxStatus.pending,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=_utcnow
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
