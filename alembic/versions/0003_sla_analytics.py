"""stage 4: notifications, case assignee/department, SLA settings

Revision ID: 0003_sla_analytics
Revises: 0002_dispatch_ui
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_sla_analytics"
down_revision = "0002_dispatch_ui"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("case_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(32), nullable=False, server_default="sent"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["case_id"], ["cases.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_notifications_case_id_kind", "notifications", ["case_id", "kind"])
    op.create_index("ix_notifications_employee_id", "notifications", ["employee_id"])
    op.create_index("ix_notifications_created_at", "notifications", ["created_at"])

    op.add_column(
        "cases",
        sa.Column("assignee_employee_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "cases",
        sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_cases_assignee_employee_id",
        "cases",
        "employees",
        ["assignee_employee_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_cases_department_id",
        "cases",
        "departments",
        ["department_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_cases_department_id", "cases", type_="foreignkey")
    op.drop_constraint("fk_cases_assignee_employee_id", "cases", type_="foreignkey")
    op.drop_column("cases", "department_id")
    op.drop_column("cases", "assignee_employee_id")

    op.drop_index("ix_notifications_created_at", table_name="notifications")
    op.drop_index("ix_notifications_employee_id", table_name="notifications")
    op.drop_index("ix_notifications_case_id_kind", table_name="notifications")
    op.drop_table("notifications")
