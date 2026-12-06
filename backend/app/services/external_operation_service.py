"""外部操作生命周期：稳定幂等键、超时 UNKNOWN、对账与安全重试。

规则：
1. provider_idempotency_key 由业务单据稳定派生，重试永远复用同一个键；
2. 请求超时 / 供应商不可达 → UNKNOWN，绝不当成 FAILED 直接重试；
3. UNKNOWN 只能通过对账（查询供应商）解决；
4. 只有对账确认「未成功且允许安全重试」时，才会回到 PENDING 重新执行。
"""

import logging
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.payment import (
    FakePaymentAdapter,
    PaymentAdapter,
    PaymentOutcome,
    PaymentQueryUnavailable,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.models.external_operation import (
    OPERATION_ALLOWED_TRANSITIONS,
    ExternalOperation,
    ExternalOperationStatus,
)
from app.services.workflow_service import safe_error

logger = logging.getLogger(__name__)

PAYMENT_PROVIDER = "fake-pay"


class IllegalOperationTransition(ValueError):
    """非法的外部操作状态迁移。"""


_payment_adapter: PaymentAdapter = FakePaymentAdapter()


def get_payment_adapter() -> PaymentAdapter:
    return _payment_adapter


def set_payment_adapter(adapter: PaymentAdapter) -> None:
    """替换支付 Adapter（测试或未来接入真实供应商时使用）。"""

    global _payment_adapter
    _payment_adapter = adapter


def stable_idempotency_key(provider: str, business_type: str, business_id: UUID) -> str:
    """稳定的供应商幂等键：同一业务单据永远得到同一个键。"""

    return f"{provider}:{business_type}:{business_id}"


def _ensure_transition(current: str, target: str) -> None:
    if target not in OPERATION_ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise IllegalOperationTransition(
            f"外部操作状态不允许从 {current} 迁移到 {target}"
        )


async def get_or_create(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    provider: str,
    operation_type: str,
    business_type: str,
    business_id: UUID,
    idempotency_key: str,
    request_snapshot: dict,
) -> tuple[ExternalOperation, bool]:
    """幂等创建外部操作，返回 (操作记录, 是否新建)。事务由调用方控制。"""

    statement = (
        insert(ExternalOperation)
        .values(
            tenant_id=tenant_id,
            provider=provider,
            operation_type=operation_type,
            business_type=business_type,
            business_id=business_id,
            provider_idempotency_key=idempotency_key,
            request_snapshot=request_snapshot,
        )
        .on_conflict_do_nothing(constraint="uq_external_operations_provider_key")
        .returning(ExternalOperation)
    )
    operation = await db.scalar(statement)
    if operation is not None:
        return operation, True

    existing = await db.scalar(
        select(ExternalOperation).where(
            ExternalOperation.tenant_id == tenant_id,
            ExternalOperation.provider == provider,
            ExternalOperation.provider_idempotency_key == idempotency_key,
        )
    )
    if existing is None:
        raise RuntimeError("外部操作记录未能创建。")
    return existing, False


async def get_operation(
    db: AsyncSession, tenant_id: UUID, operation_id: UUID
) -> ExternalOperation | None:
    return await db.scalar(
        select(ExternalOperation).where(
            ExternalOperation.id == operation_id,
            ExternalOperation.tenant_id == tenant_id,
        )
    )


async def execute(
    db: AsyncSession,
    operation: ExternalOperation,
    *,
    amount: Decimal,
    currency: str,
    adapter: PaymentAdapter | None = None,
) -> ExternalOperation:
    """执行一次外部退款请求，事务由调用方控制。

    - 已 SUCCEEDED：直接返回，不重复调用供应商；
    - UNKNOWN：先对账，确认未成功且安全可重试才继续；
    - 超时 / 不可达：进入 UNKNOWN，等待对账。
    """

    if operation.status == ExternalOperationStatus.SUCCEEDED:
        return operation
    if operation.status == ExternalOperationStatus.UNKNOWN:
        operation = await reconcile(db, operation, adapter=adapter)
        if operation.status in (
            ExternalOperationStatus.UNKNOWN,
            ExternalOperationStatus.SUCCEEDED,
        ):
            return operation
        if operation.status == ExternalOperationStatus.FAILED:
            return operation
    if operation.status == ExternalOperationStatus.FAILED:
        # 已明确失败且没有经过对账授权，不允许再次执行。
        return operation

    if operation.status in (
        ExternalOperationStatus.PENDING,
        ExternalOperationStatus.PROCESSING,
    ):
        if operation.status == ExternalOperationStatus.PENDING:
            _ensure_transition(operation.status, ExternalOperationStatus.PROCESSING)
        operation.status = ExternalOperationStatus.PROCESSING
    operation.attempt_count += 1
    client = adapter or get_payment_adapter()

    try:
        result = await client.refund(
            tenant_id=operation.tenant_id,
            idempotency_key=operation.provider_idempotency_key,
            amount=amount,
            currency=currency,
            business_id=operation.business_id,
        )
    except (ProviderTimeout, ProviderUnavailable) as exc:
        # 结果未知：禁止当作失败，必须等待查询或对账。
        operation.status = ExternalOperationStatus.UNKNOWN
        operation.last_error = safe_error(f"{type(exc).__name__}: {exc}")
        operation.next_retry_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=30)
        await db.flush()
        return operation
    except Exception as exc:
        operation.status = ExternalOperationStatus.UNKNOWN
        operation.last_error = safe_error(f"供应商异常: {exc}")
        operation.next_retry_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=30)
        await db.flush()
        return operation

    operation.provider_reference = result.reference
    operation.result_snapshot = result.raw
    if result.outcome == PaymentOutcome.SUCCEEDED:
        _ensure_transition(operation.status, ExternalOperationStatus.SUCCEEDED)
        operation.status = ExternalOperationStatus.SUCCEEDED
        operation.last_error = None
        operation.next_retry_at = None
    else:
        _ensure_transition(operation.status, ExternalOperationStatus.FAILED)
        operation.status = ExternalOperationStatus.FAILED
        operation.last_error = "供应商明确拒绝该笔操作"
        operation.next_retry_at = None
    await db.flush()
    return operation


async def reconcile(
    db: AsyncSession,
    operation: ExternalOperation,
    *,
    adapter: PaymentAdapter | None = None,
) -> ExternalOperation:
    """通过供应商查询解决 UNKNOWN，事务由调用方控制。

    - 查询不可用：保持 UNKNOWN，禁止重试；
    - 查询成功：落到 SUCCEEDED；
    - 查询失败且允许安全重试：回到 PENDING，由调用方重新执行。
    """

    if operation.status != ExternalOperationStatus.UNKNOWN:
        return operation

    client = adapter or get_payment_adapter()
    try:
        result = await client.query(
            tenant_id=operation.tenant_id,
            idempotency_key=operation.provider_idempotency_key,
        )
    except PaymentQueryUnavailable as exc:
        operation.last_error = safe_error(f"对账暂不可用: {exc}")
        operation.next_retry_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=30)
        await db.flush()
        return operation

    operation.provider_reference = result.reference or operation.provider_reference
    operation.result_snapshot = {**(operation.result_snapshot or {}), **result.raw}

    if result.outcome == PaymentOutcome.SUCCEEDED:
        _ensure_transition(operation.status, ExternalOperationStatus.SUCCEEDED)
        operation.status = ExternalOperationStatus.SUCCEEDED
        operation.last_error = None
        operation.next_retry_at = None
    elif result.outcome == PaymentOutcome.FAILED and result.safe_to_retry:
        # 对账确认未成功且安全：允许回到 PENDING 重新执行。
        _ensure_transition(operation.status, ExternalOperationStatus.PENDING)
        operation.status = ExternalOperationStatus.PENDING
        operation.last_error = "对账确认未成功，允许安全重试"
        operation.next_retry_at = await db.scalar(select(func.clock_timestamp()))
    elif result.outcome == PaymentOutcome.FAILED:
        _ensure_transition(operation.status, ExternalOperationStatus.FAILED)
        operation.status = ExternalOperationStatus.FAILED
        operation.last_error = "对账确认失败且不允许重试"
        operation.next_retry_at = None
    else:
        operation.last_error = "供应商仍无法给出确定结果"
    await db.flush()
    return operation
