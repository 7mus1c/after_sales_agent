"""给 Agent Run 表和字段添加数据库备注。

Revision ID: d3f5eac7b921
Revises: eb71d7e4a8c2
"""

from alembic import op

revision = "d3f5eac7b921"
down_revision = "eb71d7e4a8c2"
branch_labels = None
depends_on = None

TABLE_COMMENT = "Agent 后台任务表，保存请求、执行状态和最近一次执行结果"
COLUMN_COMMENTS = {
    "id": "Run 唯一 ID，对外返回为 run_id",
    "tenant_id": "任务所属租户 ID",
    "user_id": "发起任务的用户 ID",
    "message": "提交给 Agent 的原始消息",
    "idempotency_key": "客户端提交的可选幂等键，用于识别同一用户的重复请求",
    "status": "任务状态，可选值为 queued、running、completed、failed、cancelled",
    "attempt": "执行尝试编号，首次排队为 0，每次领取加一",
    "ticket_id": "执行成功时确认的唯一关联工单 ID，无法确定时为空",
    "result": "执行成功后的最终回答",
    "error": "本次尝试的失败原因",
    "created_at": "首次提交任务的时间",
    "started_at": "本次执行尝试被 Worker 领取的时间",
    "finished_at": "本次执行完成、失败或任务取消的时间",
    "deadline_at": "本次执行尝试的截止时间，用于判定超时",
}


def upgrade() -> None:
    """为已存在的表和列写入 PostgreSQL 备注。"""

    op.create_table_comment("agent_runs", TABLE_COMMENT)
    for column, description in COLUMN_COMMENTS.items():
        op.alter_column("agent_runs", column, comment=description)


def downgrade() -> None:
    """移除本次迁移写入的表和列备注。"""

    op.drop_table_comment("agent_runs", existing_comment=TABLE_COMMENT)
    for column, description in COLUMN_COMMENTS.items():
        op.alter_column(
            "agent_runs", column, existing_comment=description, comment=None
        )
