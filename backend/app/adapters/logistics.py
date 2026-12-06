"""物流 Adapter 接口与 Fake 实现。

供应商返回的原始状态必须经过标准化映射；无法识别的状态一律映射为
UNKNOWN 并保留原始值，不能猜测成「已签收」之类的终态。
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class LogisticsStatus(StrEnum):
    """标准化后的物流状态。"""

    CREATED = "created"
    PICKED_UP = "picked_up"
    IN_TRANSIT = "in_transit"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    EXCEPTION = "exception"
    RETURNED = "returned"
    UNKNOWN = "unknown"


# 供应商原始状态 → 标准状态。键统一小写，避免大小写差异导致漏映射。
_STATUS_MAPPING: dict[str, LogisticsStatus] = {
    "created": LogisticsStatus.CREATED,
    "pending_pickup": LogisticsStatus.CREATED,
    "picked_up": LogisticsStatus.PICKED_UP,
    "collected": LogisticsStatus.PICKED_UP,
    "in_transit": LogisticsStatus.IN_TRANSIT,
    "shipping": LogisticsStatus.IN_TRANSIT,
    "out_for_delivery": LogisticsStatus.OUT_FOR_DELIVERY,
    "delivering": LogisticsStatus.OUT_FOR_DELIVERY,
    "delivered": LogisticsStatus.DELIVERED,
    "signed": LogisticsStatus.DELIVERED,
    "exception": LogisticsStatus.EXCEPTION,
    "delivery_failed": LogisticsStatus.EXCEPTION,
    "returned": LogisticsStatus.RETURNED,
    "returned_to_sender": LogisticsStatus.RETURNED,
}


def normalize_logistics_status(raw_status: str | None) -> tuple[LogisticsStatus, bool]:
    """把供应商状态映射成标准状态，返回 (标准状态, 是否识别成功)。"""

    if not raw_status:
        return LogisticsStatus.UNKNOWN, False
    normalized = _STATUS_MAPPING.get(raw_status.strip().lower())
    if normalized is None:
        return LogisticsStatus.UNKNOWN, False
    return normalized, True


class LogisticsError(RuntimeError):
    """供应商异常的安全抽象：对外只暴露稳定错误码，不泄露供应商报文。"""


class LogisticsUnavailable(LogisticsError):
    """供应商暂时不可用或返回异常。"""


@dataclass(frozen=True)
class LogisticsInfo:
    """一次物流查询的标准化结果。"""

    order_no: str
    carrier: str
    tracking_no: str | None
    status: LogisticsStatus
    raw_status: str | None
    status_recognized: bool
    events: list[dict] = field(default_factory=list)


class LogisticsAdapter(Protocol):
    """物流查询接口。"""

    async def query(self, *, tenant_id: UUID, order_no: str) -> LogisticsInfo: ...


# Fake 数据：order_no → 供应商原始报文。
# 特殊键 "__provider_error__" 用于模拟供应商异常。
FAKE_LOGISTICS_DATA: dict[str, dict] = {
    "SO-1001": {
        "carrier": "SF",
        "tracking_no": "SF1001001",
        "status": "in_transit",
        "events": [
            {"at": "2026-12-01T10:00:00Z", "status": "picked_up"},
            {"at": "2026-12-02T08:00:00Z", "status": "in_transit"},
        ],
    },
    "SO-1002": {
        "carrier": "YTO",
        "tracking_no": "YTO2002002",
        "status": "SIGNED",
        "events": [{"at": "2026-12-03T09:00:00Z", "status": "signed"}],
    },
    "SO-1003": {
        "carrier": "ZTO",
        "tracking_no": None,
        "status": "some_new_status_v9",
        "events": [],
    },
}


class FakeLogisticsAdapter:
    """本地 Fake 物流供应商。

    只用于开发与测试；返回结构与真实 Adapter 完全一致。
    """

    def __init__(self, data: dict[str, dict] | None = None) -> None:
        self._data = FAKE_LOGISTICS_DATA if data is None else data

    async def query(self, *, tenant_id: UUID, order_no: str) -> LogisticsInfo:
        if self._data.get("__provider_error__"):
            raise LogisticsUnavailable("物流供应商暂时不可用")

        shipment = self._data.get(order_no)
        if shipment is None:
            # 查不到运单不是错误：返回 UNKNOWN，让上层按「暂无物流信息」展示。
            return LogisticsInfo(
                order_no=order_no,
                carrier="",
                tracking_no=None,
                status=LogisticsStatus.UNKNOWN,
                raw_status=None,
                status_recognized=False,
                events=[],
            )

        raw_status = shipment.get("status")
        status, recognized = normalize_logistics_status(raw_status)
        return LogisticsInfo(
            order_no=order_no,
            carrier=shipment.get("carrier", ""),
            tracking_no=shipment.get("tracking_no"),
            status=status,
            raw_status=raw_status,
            status_recognized=recognized,
            events=list(shipment.get("events") or []),
        )
