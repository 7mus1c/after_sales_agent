"""第十二章售后业务表：订单、退款、换货、投诉、Workflow、外部操作与 Outbox。

Revision ID: d4b8f1c7a2e6
Revises: c7a1e5b9d2f4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4b8f1c7a2e6"
down_revision: str | None = "c7a1e5b9d2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_no", sa.String(length=40), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'paid'"),
            nullable=False,
        ),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default=sa.text("'CNY'"),
            nullable=False,
        ),
        sa.Column("total_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column(
            "refunded_amount",
            sa.Numeric(18, 2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('paid', 'shipped', 'delivered', 'completed', 'cancelled')",
            name="ck_orders_status",
        ),
        sa.CheckConstraint("total_amount > 0", name="ck_orders_total_amount_positive"),
        sa.CheckConstraint(
            "refunded_amount >= 0 AND refunded_amount <= total_amount",
            name="ck_orders_refunded_amount_range",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_orders_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_orders_user_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "order_no", name="uq_orders_tenant_order_no"),
        comment="售后订单表",
    )
    op.create_index(
        "ix_orders_tenant_user", "orders", ["tenant_id", "user_id", "created_at"]
    )

    op.create_table(
        "order_items",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=False),
        sa.Column("sku", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(18, 2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("quantity > 0", name="ck_order_items_quantity_positive"),
        sa.CheckConstraint("unit_price >= 0", name="ck_order_items_price_non_negative"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_order_items_order",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_id", "sku", name="uq_order_items_order_sku"),
        comment="订单商品明细表",
    )
    op.create_index("ix_order_items_order", "order_items", ["order_id"])

    op.create_table(
        "refunds",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default=sa.text("'CNY'"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=1000), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "external_operation_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column("failure_code", sa.String(length=100), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'awaiting_approval', 'processing', "
            "'succeeded', 'failed', 'unknown', 'cancelled')",
            name="ck_refunds_status",
        ),
        sa.CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        sa.CheckConstraint("version >= 1", name="ck_refunds_version_positive"),
        sa.CheckConstraint(
            "(status IN ('succeeded') AND refunded_at IS NOT NULL) "
            "OR (status <> 'succeeded')",
            name="ck_refunds_succeeded_at",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_refunds_order",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_refunds_user_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_refunds_tenant_idempotency"
        ),
        comment="退款申请表",
    )
    op.create_index(
        "ix_refunds_tenant_status", "refunds", ["tenant_id", "status", "created_at"]
    )
    op.create_index("ix_refunds_order", "refunds", ["order_id", "status"])

    op.create_table(
        "exchanges",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_item_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("original_product_id", sa.String(length=64), nullable=False),
        sa.Column("original_sku", sa.String(length=64), nullable=False),
        sa.Column("target_product_id", sa.String(length=64), nullable=False),
        sa.Column("target_sku", sa.String(length=64), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=1000), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "inventory_reservation_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'awaiting_approval', 'reserved', 'processing', "
            "'succeeded', 'failed', 'unknown', 'cancelled')",
            name="ck_exchanges_status",
        ),
        sa.CheckConstraint("quantity > 0", name="ck_exchanges_quantity_positive"),
        sa.CheckConstraint("version >= 1", name="ck_exchanges_version_positive"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_exchanges_order",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["order_item_id"],
            ["order_items.id"],
            name="fk_exchanges_order_item",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_exchanges_user_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_exchanges_tenant_idempotency"
        ),
        comment="换货申请表",
    )
    op.create_index(
        "ix_exchanges_tenant_status", "exchanges", ["tenant_id", "status", "created_at"]
    )
    op.create_index("ix_exchanges_order", "exchanges", ["order_id", "status"])

    op.create_table(
        "complaints",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ticket_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("assignee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "level",
            sa.String(length=20),
            server_default=sa.text("'medium'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'open'"),
            nullable=False,
        ),
        sa.Column("escalation_reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "level IN ('low', 'medium', 'high', 'critical')",
            name="ck_complaints_level",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'assigned', 'processing', 'resolved')",
            name="ck_complaints_status",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_complaints_order",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name="fk_complaints_ticket",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            name="fk_complaints_creator_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "assignee_id"],
            ["users.tenant_id", "users.id"],
            name="fk_complaints_assignee_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="投诉表",
    )
    op.create_index(
        "ix_complaints_tenant_status",
        "complaints",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index("ix_complaints_order", "complaints", ["order_id"])

    op.create_table(
        "complaint_actions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("complaint_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action_type", sa.String(length=30), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("from_level", sa.String(length=20), nullable=True),
        sa.Column("to_level", sa.String(length=20), nullable=True),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action_type IN ('created', 'escalated', 'assigned', 'status_changed')",
            name="ck_complaint_actions_type",
        ),
        sa.ForeignKeyConstraint(
            ["complaint_id"],
            ["complaints.id"],
            name="fk_complaint_actions_complaint",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="投诉操作审计表",
    )
    op.create_index(
        "ix_complaint_actions_complaint",
        "complaint_actions",
        ["complaint_id", "created_at"],
    )

    op.create_table(
        "after_sales_workflows",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_type", sa.String(length=20), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "current_step",
            sa.String(length=40),
            server_default=sa.text("'created'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column(
            "retry_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("idempotency_key", sa.String(length=80), nullable=False),
        sa.Column("lease_owner", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "fencing_token", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "business_type IN ('refund', 'exchange', 'complaint')",
            name="ck_workflows_business_type",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'waiting_approval', "
            "'succeeded', 'failed', 'cancelled')",
            name="ck_workflows_status",
        ),
        sa.CheckConstraint(
            "current_step IN ('created', 'awaiting_approval', 'approval_stale', "
            "'executing_external', 'reserving_inventory', 'completed', "
            "'failed', 'cancelled')",
            name="ck_workflows_step",
        ),
        sa.CheckConstraint(
            "retry_count >= 0", name="ck_workflows_retry_non_negative"
        ),
        sa.CheckConstraint("version >= 1", name="ck_workflows_version_positive"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_workflows_tenant"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "business_type",
            "business_id",
            name="uq_workflows_business",
        ),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_workflows_tenant_idempotency"
        ),
        comment="售后业务 Workflow，记录可恢复的推进进度",
    )
    op.create_index(
        "ix_workflows_dispatch",
        "after_sales_workflows",
        ["status", "current_step", "updated_at"],
    )
    op.create_index(
        "ix_workflows_tenant",
        "after_sales_workflows",
        ["tenant_id", "business_type", "created_at"],
    )

    op.create_table(
        "external_operations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("operation_type", sa.String(length=50), nullable=False),
        sa.Column("business_type", sa.String(length=30), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider_idempotency_key", sa.String(length=120), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("provider_reference", sa.String(length=120), nullable=True),
        sa.Column(
            "request_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "result_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column(
            "attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'succeeded', 'failed', 'unknown')",
            name="ck_external_operations_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0", name="ck_external_operations_attempt_non_negative"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_external_operations_tenant"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_idempotency_key",
            name="uq_external_operations_provider_key",
        ),
        comment="外部供应商操作记录，用于幂等重试与对账",
    )
    op.create_index(
        "ix_external_operations_business",
        "external_operations",
        ["tenant_id", "business_type", "business_id"],
    )
    op.create_index(
        "ix_external_operations_status",
        "external_operations",
        ["status", "next_retry_at"],
    )

    op.create_table(
        "outbox_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("aggregate_type", sa.String(length=40), nullable=False),
        sa.Column("aggregate_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=60), nullable=False),
        sa.Column("logical_key", sa.String(length=120), nullable=False),
        sa.Column(
            "payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "retry_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'published', 'failed')",
            name="ck_outbox_events_status",
        ),
        sa.CheckConstraint(
            "retry_count >= 0", name="ck_outbox_events_retry_non_negative"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_outbox_events_tenant"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "aggregate_type",
            "aggregate_id",
            "event_type",
            "logical_key",
            name="uq_outbox_logical_event",
        ),
        comment="事务性 Outbox 事件表",
    )
    op.create_index(
        "ix_outbox_pending",
        "outbox_events",
        ["status", "next_retry_at", "created_at"],
    )

    op.create_table(
        "inventory_stocks",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=False),
        sa.Column("available_quantity", sa.Integer(), nullable=False),
        sa.Column(
            "reserved_quantity",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "available_quantity >= 0", name="ck_inventory_stocks_available"
        ),
        sa.CheckConstraint(
            "reserved_quantity >= 0", name="ck_inventory_stocks_reserved"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_inventory_stocks_tenant"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "product_id", name="uq_inventory_stocks_tenant_product"
        ),
        comment="商品库存表（本地 Fake 实现）",
    )

    op.create_table(
        "inventory_reservations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'reserved'"),
            nullable=False,
        ),
        sa.Column("business_type", sa.String(length=20), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('reserved', 'released')",
            name="ck_inventory_reservations_status",
        ),
        sa.CheckConstraint(
            "quantity > 0", name="ck_inventory_reservations_quantity"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_inventory_reservations_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "business_type",
            "business_id",
            "product_id",
            name="uq_inventory_reservations_business_product",
        ),
        comment="换货库存预留记录，用于幂等预留与释放",
    )
    op.create_index(
        "ix_inventory_reservations_business",
        "inventory_reservations",
        ["tenant_id", "business_id"],
    )

    # RunEvent 增加稳定逻辑事件身份：重复投递不再分配新的 seq。
    op.add_column(
        "run_events",
        sa.Column(
            "logical_event_key",
            sa.String(length=128),
            nullable=True,
            comment="稳定的逻辑事件标识，供 Outbox 重复投递时去重",
        ),
    )
    op.create_unique_constraint(
        "uq_run_events_run_logical_key",
        "run_events",
        ["run_id", "logical_event_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_run_events_run_logical_key", "run_events", type_="unique"
    )
    op.drop_column("run_events", "logical_event_key")

    op.drop_index(
        "ix_inventory_reservations_business", table_name="inventory_reservations"
    )
    op.drop_table("inventory_reservations")
    op.drop_table("inventory_stocks")
    op.drop_index("ix_outbox_pending", table_name="outbox_events")
    op.drop_table("outbox_events")
    op.drop_index(
        "ix_external_operations_status", table_name="external_operations"
    )
    op.drop_index(
        "ix_external_operations_business", table_name="external_operations"
    )
    op.drop_table("external_operations")
    op.drop_index("ix_workflows_tenant", table_name="after_sales_workflows")
    op.drop_index("ix_workflows_dispatch", table_name="after_sales_workflows")
    op.drop_table("after_sales_workflows")
    op.drop_index(
        "ix_complaint_actions_complaint", table_name="complaint_actions"
    )
    op.drop_table("complaint_actions")
    op.drop_index("ix_complaints_order", table_name="complaints")
    op.drop_index("ix_complaints_tenant_status", table_name="complaints")
    op.drop_table("complaints")
    op.drop_index("ix_exchanges_order", table_name="exchanges")
    op.drop_index("ix_exchanges_tenant_status", table_name="exchanges")
    op.drop_table("exchanges")
    op.drop_index("ix_refunds_order", table_name="refunds")
    op.drop_index("ix_refunds_tenant_status", table_name="refunds")
    op.drop_table("refunds")
    op.drop_index("ix_order_items_order", table_name="order_items")
    op.drop_table("order_items")
    op.drop_index("ix_orders_tenant_user", table_name="orders")
    op.drop_table("orders")
