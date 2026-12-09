"""为 agent_runs 增加 W3C Trace Context 持久化字段。

API 与 Worker 是独立进程，AsyncLocal/ContextVar 无法跨进程传播。
创建 Run 时把当前 Span 的 traceparent/tracestate 随记录落库，
Worker 领取后即可把执行 Span 关联到同一条 Trace。

Revision ID: f21a7c8e9b01
Revises: c19a7d3f5e82
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f21a7c8e9b01"
down_revision: str | None = "c19a7d3f5e82"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column(
            "trace_parent",
            sa.String(length=128),
            nullable=True,
            comment=(
                "创建该 Run 的 API 请求 W3C traceparent；"
                "Worker 领取后据此把执行 Span 关联到同一 Trace"
            ),
        ),
    )
    op.add_column(
        "agent_runs",
        sa.Column(
            "trace_state",
            sa.String(length=512),
            nullable=True,
            comment="W3C tracestate，可为空；与 traceparent 一起持久化",
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "trace_state")
    op.drop_column("agent_runs", "trace_parent")
