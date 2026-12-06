"""外部供应商 Adapter 层。

本轮只提供 Fake 实现：真实支付/物流供应商尚未接入，Adapter 接口保持不变，
后续替换实现即可，业务层不感知具体供应商。
"""

from app.adapters.logistics import (
    FAKE_LOGISTICS_DATA,
    FakeLogisticsAdapter,
    LogisticsAdapter,
    LogisticsError,
    LogisticsInfo,
    LogisticsStatus,
    normalize_logistics_status,
)
from app.adapters.payment import (
    FakePaymentAdapter,
    PaymentAdapter,
    PaymentError,
    PaymentOutcome,
    PaymentQueryResult,
    PaymentResult,
    ProviderTimeout,
    ProviderUnavailable,
)

__all__ = [
    "FAKE_LOGISTICS_DATA",
    "FakeLogisticsAdapter",
    "FakePaymentAdapter",
    "LogisticsAdapter",
    "LogisticsError",
    "LogisticsInfo",
    "LogisticsStatus",
    "PaymentAdapter",
    "PaymentError",
    "PaymentOutcome",
    "PaymentQueryResult",
    "PaymentResult",
    "ProviderTimeout",
    "ProviderUnavailable",
    "normalize_logistics_status",
]
