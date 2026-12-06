"""支付 Adapter 接口与 Fake 实现。

Fake Adapter 必须能模拟五种场景：
- 成功；
- 明确失败；
- 请求超时但实际成功；
- 请求超时且实际未成功；
- 查询结果暂时不可用。

超时一律抛 ProviderTimeout，由 Service 落成 UNKNOWN，禁止直接当失败重试。
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class PaymentOutcome(StrEnum):
    """供应商侧的真实结果。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


class PaymentError(RuntimeError):
    """支付供应商异常的安全抽象。"""


class ProviderTimeout(PaymentError):
    """请求超时：结果未知，必须通过对账确认。"""


class ProviderUnavailable(PaymentError):
    """供应商不可用：可以稍后重试（请求是否到达不确定）。"""


class PaymentQueryUnavailable(PaymentError):
    """查询接口暂时不可用，无法完成对账。"""


@dataclass(frozen=True)
class PaymentResult:
    """一次退款请求的供应商结果。"""

    reference: str | None
    outcome: PaymentOutcome
    raw: dict


@dataclass(frozen=True)
class PaymentQueryResult:
    """对账查询结果。outcome 为 None 表示供应商仍无法给出确定结果。"""

    reference: str | None
    outcome: PaymentOutcome | None
    safe_to_retry: bool
    raw: dict


class PaymentAdapter(Protocol):
    """支付 / 退款出款接口。"""

    async def refund(
        self,
        *,
        tenant_id: UUID,
        idempotency_key: str,
        amount: Decimal,
        currency: str,
        business_id: UUID,
    ) -> PaymentResult: ...

    async def query(
        self, *, tenant_id: UUID, idempotency_key: str
    ) -> PaymentQueryResult: ...


class FakeScenario(StrEnum):
    """Fake 供应商可模拟的场景。"""

    SUCCESS = "success"
    DECLINE = "decline"
    TIMEOUT_SUCCESS = "timeout_success"
    TIMEOUT_FAIL = "timeout_fail"
    QUERY_UNAVAILABLE = "query_unavailable"


FAKE_PAYMENT_SCENARIOS: dict[str, FakeScenario] = {}

# 查询接口可用性与退款请求结果分开控制：
# 场景决定「退款请求」的结果，这里决定「查询/对账」是否可用。
FAKE_QUERY_UNAVAILABLE_KEYS: set[str] = set()


def _scenario_for(key: str) -> FakeScenario:
    """按幂等键查场景；未登记的键默认成功，便于常规流程测试。"""

    return FAKE_PAYMENT_SCENARIOS.get(key, FakeScenario.SUCCESS)


def set_fake_scenario(key: str, scenario: FakeScenario | str) -> None:
    """登记某个幂等键对应的 Fake 场景（测试与本地演示使用）。"""

    scenario = FakeScenario(scenario)
    FAKE_PAYMENT_SCENARIOS[key] = scenario
    if scenario is FakeScenario.QUERY_UNAVAILABLE:
        FAKE_QUERY_UNAVAILABLE_KEYS.add(key)


def set_fake_query_unavailable(
    key: str, unavailable: bool = True
) -> None:
    """单独控制查询接口是否可用，不改变退款请求本身的结果。"""

    if unavailable:
        FAKE_QUERY_UNAVAILABLE_KEYS.add(key)
    else:
        FAKE_QUERY_UNAVAILABLE_KEYS.discard(key)


def reset_fake_scenarios() -> None:
    FAKE_PAYMENT_SCENARIOS.clear()
    FAKE_QUERY_UNAVAILABLE_KEYS.clear()


class FakePaymentAdapter:
    """本地 Fake 支付供应商。

    超时场景会先记录「供应商侧真实结果」，再抛超时；
    之后 query() 可以据此完成对账，完整复现「超时但实际成功/失败」。
    """

    provider = "fake-pay"

    def __init__(self) -> None:
        # 供应商侧结果账本：幂等键 → 真实结果。
        self._ledger: dict[str, PaymentQueryResult] = {}

    async def refund(
        self,
        *,
        tenant_id: UUID,
        idempotency_key: str,
        amount: Decimal,
        currency: str,
        business_id: UUID,
    ) -> PaymentResult:
        scenario = _scenario_for(idempotency_key)
        reference = f"fake-{idempotency_key[:24]}"
        raw = {
            "provider": self.provider,
            "amount": str(amount),
            "currency": currency,
            "business_id": str(business_id),
            "scenario": scenario.value,
        }

        if scenario is FakeScenario.SUCCESS:
            self._ledger[idempotency_key] = PaymentQueryResult(
                reference=reference,
                outcome=PaymentOutcome.SUCCEEDED,
                safe_to_retry=False,
                raw=raw,
            )
            return PaymentResult(reference, PaymentOutcome.SUCCEEDED, raw)

        if scenario is FakeScenario.DECLINE:
            self._ledger[idempotency_key] = PaymentQueryResult(
                reference=reference,
                outcome=PaymentOutcome.FAILED,
                safe_to_retry=True,
                raw=raw,
            )
            return PaymentResult(reference, PaymentOutcome.FAILED, raw)

        if scenario is FakeScenario.TIMEOUT_SUCCESS:
            # 请求超时，但供应商实际已出款成功。
            self._ledger[idempotency_key] = PaymentQueryResult(
                reference=reference,
                outcome=PaymentOutcome.SUCCEEDED,
                safe_to_retry=False,
                raw={**raw, "actually": "succeeded"},
            )
            raise ProviderTimeout("支付供应商请求超时")

        if scenario is FakeScenario.TIMEOUT_FAIL:
            # 请求超时，供应商实际未出款，允许对账后安全重试。
            self._ledger[idempotency_key] = PaymentQueryResult(
                reference=reference,
                outcome=PaymentOutcome.FAILED,
                safe_to_retry=True,
                raw={**raw, "actually": "failed"},
            )
            raise ProviderTimeout("支付供应商请求超时")

        # QUERY_UNAVAILABLE：退款请求本身超时（结果未知），
        # 但供应商实际已出款；查询接口随后不可用，必须等对账恢复。
        self._ledger[idempotency_key] = PaymentQueryResult(
            reference=reference,
            outcome=PaymentOutcome.SUCCEEDED,
            safe_to_retry=False,
            raw={**raw, "actually": "succeeded"},
        )
        raise ProviderTimeout("支付供应商请求超时")

    async def query(
        self, *, tenant_id: UUID, idempotency_key: str
    ) -> PaymentQueryResult:
        if idempotency_key in FAKE_QUERY_UNAVAILABLE_KEYS:
            raise PaymentQueryUnavailable("支付供应商查询接口暂时不可用")

        result = self._ledger.get(idempotency_key)
        if result is None:
            raise PaymentQueryUnavailable("支付供应商暂无该笔操作记录")
        return result
