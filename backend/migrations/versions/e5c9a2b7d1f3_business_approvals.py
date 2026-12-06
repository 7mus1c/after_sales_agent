"""审批单支持业务审批：无需 Agent Run，直接关联原业务单据。

Revision ID: e5c9a2b7d1f3
Revises: d4b8f1c7a2e6
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5c9a2b7d1f3"
down_revision: str | None = "d4b8f1c7a2e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "approvals", "run_id", existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column("approvals", "attempt", existing_type=sa.Integer(), nullable=True)
    op.alter_column(
        "approvals", "tool_call_id", existing_type=sa.String(length=128),
        nullable=True,
    )
    op.add_column(
        "approvals",
        sa.Column(
            "business_type",
            sa.String(length=20),
            nullable=True,
            comment="关联业务类型：refund、exchange",
        ),
    )
    op.add_column(
        "approvals",
        sa.Column(
            "business_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="关联业务单据 ID",
        ),
    )
    op.create_index(
        "ix_approvals_business",
        "approvals",
        ["tenant_id", "business_type", "business_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_approvals_business", table_name="approvals")
    op.drop_column("approvals", "business_id")
    op.drop_column("approvals", "business_type")
    # 回退前清理业务审批（Run 为空）记录，否则无法恢复非空约束。
    op.execute("DELETE FROM approvals WHERE run_id IS NULL")
    op.alter_column(
        "approvals", "tool_call_id", existing_type=sa.String(length=128),
        nullable=False,
    )
    op.alter_column("approvals", "attempt", existing_type=sa.Integer(), nullable=False)
    op.alter_column(
        "approvals", "run_id", existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
