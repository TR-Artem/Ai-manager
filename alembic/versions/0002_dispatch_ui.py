"""stage 3: app_users, automation flags, message processing status

Revision ID: 0002_dispatch_ui
Revises: 0001_initial_schema
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_dispatch_ui"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "companies",
        sa.Column(
            "automation_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "automation_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "categories",
        sa.Column(
            "automation_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "inbound_messages",
        sa.Column(
            "processing_status",
            sa.String(32),
            nullable=False,
            server_default="pending",
        ),
    )
    # Бэкфилл для строк, созданных до этапа 3: уже классифицированные и
    # отфильтрованные сообщения не должны повторно попасть в группировку.
    op.execute(
        "UPDATE inbound_messages SET processing_status = 'classified' WHERE case_id IS NOT NULL"
    )
    op.execute(
        "UPDATE inbound_messages SET processing_status = 'filtered' "
        "WHERE case_id IS NULL AND ("
        "direction::text IN ('outbound', 'system') OR message_type = 'system')"
    )
    op.create_index(
        "ix_inbound_messages_external_chat_id_processing_status",
        "inbound_messages",
        ["external_chat_id", "processing_status"],
    )

    op.create_table(
        "app_users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("username", sa.String(100), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("username", name="uq_app_users_username"),
    )


def downgrade() -> None:
    op.drop_table("app_users")
    op.drop_index(
        "ix_inbound_messages_external_chat_id_processing_status",
        table_name="inbound_messages",
    )
    op.drop_column("inbound_messages", "processing_status")
    op.drop_column("categories", "automation_enabled")
    op.drop_column("chats", "automation_enabled")
    op.drop_column("companies", "automation_enabled")
