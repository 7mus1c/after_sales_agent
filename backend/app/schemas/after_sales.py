from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RefundCreate(BaseModel):
    order_id: UUID
    amount: Decimal = Field(gt=0, description="退款金额，必须大于 0")
    reason: str = Field(min_length=1, max_length=1000)


class RefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: UUID
    amount: Decimal
    currency: str
    reason: str
    status: str
    version: int
    approval_id: UUID | None
    external_operation_id: UUID | None
    failure_code: str | None
    last_error: str | None
    refunded_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ExchangeCreate(BaseModel):
    order_id: UUID
    sku: str = Field(min_length=1, max_length=64, description="原商品 SKU")
    target_product_id: str = Field(min_length=1, max_length=64)
    target_sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0, le=100)
    reason: str = Field(min_length=1, max_length=1000)


class ExchangeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: UUID
    original_product_id: str
    original_sku: str
    target_product_id: str
    target_sku: str
    quantity: int
    status: str
    version: int
    inventory_reservation_id: UUID | None
    approval_id: UUID | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class ComplaintCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)
    level: Literal["low", "medium", "high", "critical"] = "medium"
    order_id: UUID | None = None
    ticket_id: UUID | None = None


class ComplaintEscalate(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    new_level: Literal["low", "medium", "high", "critical"]


class ComplaintResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: UUID | None
    ticket_id: UUID | None
    created_by: UUID
    assignee_id: UUID | None
    title: str
    description: str
    level: str
    status: str
    escalation_reason: str | None
    created_at: datetime
    updated_at: datetime


class ComplaintActionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    action_type: str
    actor_id: UUID
    reason: str | None
    from_level: str | None
    to_level: str | None
    detail: dict | None
    created_at: datetime
