from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class OrderItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    product_id: str
    sku: str
    name: str
    quantity: int
    unit_price: Decimal


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_no: str
    status: str
    currency: str
    total_amount: Decimal
    refunded_amount: Decimal
    paid_at: datetime | None
    created_at: datetime
    items: list[OrderItemResponse] = []


class OrderListResponse(BaseModel):
    items: list[OrderResponse]
    total: int
    page: int
    page_size: int


class LogisticsResponse(BaseModel):
    order_id: UUID
    order_no: str
    carrier: str
    tracking_no: str | None
    status: str
    raw_status: str | None
    status_recognized: bool
    events: list[dict]
