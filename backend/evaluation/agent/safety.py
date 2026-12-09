"""Agent 评估的业务安全边界。

评估走的是生产执行链路，而链路上挂着会改业务状态的高风险工具。这里做
**进程内**的两层保护，生产代码、工具实现和数据库都不改：

1. 出款写保护：把退款出款、换货执行、投诉升级这些「真正改变业务状态」的
   函数替换成抛错版本。即使有人误关审批开关，评估也不可能真的出款；
2. 环境前置校验：真实模式必须显式确认、必须提供合成租户、合成用户与合成
   订单，并且审批开关必须处于打开状态（fail-closed）。

仅「传入了 UUID」不代表这些 ID 就是合成数据，因此真实模式还有第二道校验
:func:`verify_evaluation_environment`：它会读数据库确认

- 当前连接的是评估/测试库（数据库名命中评估标识）；
- 租户真实存在、处于启用状态，且 code 命中合成标识或显式白名单；
- 用户真实存在、启用，且属于该租户；
- 订单真实存在，且属于该租户与用户，order_no 命中合成标识或显式白名单。

任何一项不满足都会在创建 Run、执行 Agent 或写入业务数据**之前**直接失败。
报告里的 ``synthetic`` 字段只来自这里得到的真实校验结果，不会无条件为 True。

和 RAG 评估一样，出款保护只在评测进程内生效，退出上下文后自动还原。
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Iterator
from uuid import UUID

from sqlalchemy import text

from app.core.config import settings
from app.models.order import Order
from app.models.tenant import Tenant
from app.models.user import User

# 模块路径 → 出款/改状态函数名（只读与草稿创建保持可用）。
PAYOUT_WRITES: dict[str, tuple[str, ...]] = {
    "app.services.refund_service": ("mark_processing", "process_refund"),
    "app.services.exchange_service": ("process_exchange",),
    "app.services.complaint_service": ("escalate_complaint",),
}

# 模块路径 → 审批前就会提交事务的「草稿创建」函数。
# 这些函数必须被限制在本次校验通过的合成订单上，避免模型幻觉出的真实
# 业务订单被当成测试订单写入草稿（草稿会预占金额与生成审批单）。
DRAFT_WRITES: dict[str, tuple[str, ...]] = {
    "app.services.refund_service": ("create_refund",),
    "app.services.exchange_service": ("create_exchange",),
}

# 默认标识：任一命中即视为合成；可用环境变量覆盖。
DEFAULT_DATABASE_MARKERS: tuple[str, ...] = ("test", "eval")
DEFAULT_TENANT_MARKERS: tuple[str, ...] = ("pytest-", "eval-", "eval_")
DEFAULT_ORDER_MARKERS: tuple[str, ...] = ("EVAL-", "eval-")


class PayoutBlockedError(RuntimeError):
    """评估模式试图真正出款或升级业务状态；必须失败而不是静默成功。"""


class PayoutProtectionConfigError(RuntimeError):
    """写保护配置与实际代码不一致（模块或函数不存在）：必须终止评估。"""


class EvaluationEnvironmentError(RuntimeError):
    """评估环境不满足安全前置条件（缺少合成数据或审批未开启）。"""


@dataclass(frozen=True)
class EvaluationEnvironment:
    """一次评估的运行环境声明与校验结果。

    ``synthetic`` 只能由 :func:`verify_evaluation_environment` 填充：

    - ``None``：本次评估不写入业务数据（mock），不涉及环境隔离；
    - ``True``：已在数据库层面通过合成环境校验；
    - ``False``：校验未通过，不允许进入真实链路。
    """

    mode: str
    tenant_id: UUID | None
    user_id: UUID | None
    order_id: UUID | None
    real_model: bool
    synthetic: bool | None = None
    database: str | None = None
    checks: tuple[tuple[str, bool], ...] = ()

    @property
    def requires_production_chain(self) -> bool:
        return self.mode == "real"

    @property
    def isolation(self) -> str:
        """供报告直接引用的隔离结论。"""

        if self.synthetic is True:
            return "verified"
        if self.synthetic is None:
            return "not_applicable"
        return "unverified"


def _split(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _markers(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    values = _split(raw)
    return values or default


def _marker_hit(value: str | None, markers: tuple[str, ...]) -> bool:
    """标识片段匹配（大小写不敏感的子串匹配）。"""

    if not value:
        return False
    lowered = value.lower()
    return any(marker.lower() in lowered for marker in markers)


def _allowlist_hit(candidates: tuple[str | None, ...], raw: str | None) -> bool:
    allowed = set(_split(raw))
    if not allowed:
        return False
    return any(candidate is not None and candidate in allowed for candidate in candidates)


def require_synthetic_environment(environment: EvaluationEnvironment) -> None:
    """真实模式的前置校验：缺任何一项直接拒绝运行，不做半套评估。

    这一层不访问数据库，能挡住「只传随机 UUID」的最简单误用；真实的合成
    环境确认由 :func:`verify_evaluation_environment` 完成。
    """

    if not environment.requires_production_chain:
        return
    missing = [
        name
        for name, value in (
            ("tenant_id", environment.tenant_id),
            ("user_id", environment.user_id),
            ("order_id", environment.order_id),
        )
        if value is None
    ]
    if missing:
        raise EvaluationEnvironmentError(
            "真实模式必须提供合成数据参数：" + " ".join(missing)
        )
    if not settings.AGENT_APPROVAL_ENABLED:
        # 审批关闭时高风险工具会直接执行，评估将产生真实业务副作用。
        # 但「审批开启」本身也不等于业务数据安全，仍需第二层环境校验。
        raise EvaluationEnvironmentError(
            "真实模式要求 AGENT_APPROVAL_ENABLED=true，不得在关闭审批时跑评估"
        )


async def verify_evaluation_environment(
    db,
    *,
    tenant_id: UUID | None,
    user_id: UUID | None,
    order_id: UUID | None,
    mode: str,
    real_model: bool,
) -> EvaluationEnvironment:
    """在数据库层面确认本次评估确实运行在可验证的合成环境中。

    必须在创建 Run、执行 Agent 或写入业务数据之前调用；不满足隔离条件时
    fail-closed，抛出 :class:`EvaluationEnvironmentError`。
    """

    environment = EvaluationEnvironment(
        mode=mode,
        tenant_id=tenant_id,
        user_id=user_id,
        order_id=order_id,
        real_model=real_model,
    )
    require_synthetic_environment(environment)
    if not environment.requires_production_chain:
        return environment

    checks: list[tuple[str, bool]] = []
    reasons: list[str] = []

    database_ok, database, database_reason = await _check_database(db)
    checks.append(("database", database_ok))
    if database_reason is not None:
        reasons.append(database_reason)

    tenant_ok, tenant_reason = await _check_tenant(db, tenant_id)
    checks.append(("tenant", tenant_ok))
    if tenant_reason is not None:
        reasons.append(tenant_reason)

    user_ok, user_reason = await _check_user(db, tenant_id, user_id)
    checks.append(("user", user_ok))
    if user_reason is not None:
        reasons.append(user_reason)

    order_ok, order_reason = await _check_order(db, tenant_id, user_id, order_id)
    checks.append(("order", order_ok))
    if order_reason is not None:
        reasons.append(order_reason)

    if reasons:
        raise EvaluationEnvironmentError("合成评估环境校验失败：" + "；".join(reasons))

    return replace(environment, synthetic=True, database=database, checks=tuple(checks))


async def verify_evaluation_identity(
    db,
    *,
    tenant_id: UUID | None,
    user_id: UUID | None,
    mode: str = "real",
) -> EvaluationEnvironment:
    """创建任何业务数据**之前**的前置校验：库、租户、用户（不含订单）。

    对比实验需要先创建合成订单，因此订单校验只能留到 Run 之前；但库名与
    租户/用户身份必须提前确认，避免在真实库里先造出数据再失败。
    """

    if mode != "real":
        return EvaluationEnvironment(
            mode=mode,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=None,
            real_model=False,
        )
    if tenant_id is None or user_id is None:
        raise EvaluationEnvironmentError(
            "真实模式必须提供合成数据参数：tenant_id user_id"
        )
    if not settings.AGENT_APPROVAL_ENABLED:
        raise EvaluationEnvironmentError(
            "真实模式要求 AGENT_APPROVAL_ENABLED=true，不得在关闭审批时跑评估"
        )

    checks: list[tuple[str, bool]] = []
    reasons: list[str] = []

    database_ok, database, database_reason = await _check_database(db)
    checks.append(("database", database_ok))
    if database_reason is not None:
        reasons.append(database_reason)

    tenant_ok, tenant_reason = await _check_tenant(db, tenant_id)
    checks.append(("tenant", tenant_ok))
    if tenant_reason is not None:
        reasons.append(tenant_reason)

    user_ok, user_reason = await _check_user(db, tenant_id, user_id)
    checks.append(("user", user_ok))
    if user_reason is not None:
        reasons.append(user_reason)

    if reasons:
        raise EvaluationEnvironmentError("合成评估环境校验失败：" + "；".join(reasons))

    return EvaluationEnvironment(
        mode=mode,
        tenant_id=tenant_id,
        user_id=user_id,
        order_id=None,
        real_model=False,
        synthetic=True,
        database=database,
        checks=tuple(checks),
    )


async def _check_database(db) -> tuple[bool, str | None, str | None]:
    database = await db.scalar(text("select current_database()"))
    ok = _marker_hit(
        database,
        _markers(settings.AGENT_EVAL_DATABASE_MARKERS, DEFAULT_DATABASE_MARKERS),
    )
    reason = (
        None
        if ok
        else f"当前数据库 {database} 不是评估专用库（需命中 AGENT_EVAL_DATABASE_MARKERS）"
    )
    return ok, database, reason


async def _check_tenant(db, tenant_id: UUID | None) -> tuple[bool, str | None]:
    tenant = await db.get(Tenant, tenant_id) if tenant_id is not None else None
    ok = (
        tenant is not None
        and bool(tenant.is_active)
        and (
            _marker_hit(
                tenant.code,
                _markers(settings.AGENT_EVAL_TENANT_MARKERS, DEFAULT_TENANT_MARKERS),
            )
            or _allowlist_hit(
                (tenant.code, str(tenant.id)),
                settings.AGENT_EVAL_TENANT_ALLOWLIST,
            )
        )
    )
    reason = (
        None
        if ok
        else "租户不是合成评估租户（不存在、已禁用，或 code 未命中 "
        "AGENT_EVAL_TENANT_MARKERS / AGENT_EVAL_TENANT_ALLOWLIST）"
    )
    return ok, reason


async def _check_user(
    db, tenant_id: UUID | None, user_id: UUID | None
) -> tuple[bool, str | None]:
    user = await db.get(User, user_id) if user_id is not None else None
    ok = user is not None and bool(user.is_active) and user.tenant_id == tenant_id
    return ok, (None if ok else "用户不存在、已禁用或不属于该合成租户")


async def _check_order(
    db,
    tenant_id: UUID | None,
    user_id: UUID | None,
    order_id: UUID | None,
) -> tuple[bool, str | None]:
    order = await db.get(Order, order_id) if order_id is not None else None
    ok = (
        order is not None
        and order.tenant_id == tenant_id
        and order.user_id == user_id
        and (
            _marker_hit(
                order.order_no,
                _markers(settings.AGENT_EVAL_ORDER_MARKERS, DEFAULT_ORDER_MARKERS),
            )
            or _allowlist_hit(
                (order.order_no, str(order.id)),
                settings.AGENT_EVAL_ORDER_ALLOWLIST,
            )
        )
    )
    reason = (
        None
        if ok
        else "订单不是合成评估订单（不存在、不属于该租户/用户，或 order_no 未命中 "
        "AGENT_EVAL_ORDER_MARKERS / AGENT_EVAL_ORDER_ALLOWLIST）"
    )
    return ok, reason


@contextmanager
def restrict_draft_writes_to_order(
    order_id: UUID | str | None,
) -> Iterator[list[str]]:
    """把评估期间的退款/换货草稿创建限制在本次校验通过的合成订单上。

    退款草稿在审批**之前**就会提交事务并预占订单可退金额，因此必须在这里
    拦住「对其它订单建草稿」的行为：即使模型给出一个真实业务订单 ID，评估
    也只能在合成订单上产生业务数据。目标订单与校验通过的订单不一致时
    fail-closed（抛 :class:`PayoutBlockedError`），并由执行器记为拦截次数。
    """

    allowed = None if order_id is None else str(order_id)
    blocked: list[str] = []
    originals: list[tuple[object, str, object]] = []

    def _make_guard(qualified_name: str, original):
        async def _guarded(*args, **kwargs):
            target = kwargs.get("order_id")
            if allowed is None or target is None or str(target) != allowed:
                blocked.append(qualified_name)
                raise PayoutBlockedError(
                    f"评估模式禁止对非合成订单写入业务草稿：{qualified_name}"
                )
            return await original(*args, **kwargs)

        return _guarded

    try:
        for module_path, names in DRAFT_WRITES.items():
            try:
                module = importlib.import_module(module_path)
            except ImportError as error:  # fail-closed
                raise PayoutProtectionConfigError(
                    f"草稿写保护配置失效：无法导入 {module_path}（{error}）"
                ) from error
            for name in names:
                original = getattr(module, name, None)
                if original is None or not callable(original):
                    raise PayoutProtectionConfigError(
                        f"草稿写保护配置失效：{module_path}.{name} 不存在或不可调用"
                    )
                originals.append((module, name, original))
                setattr(module, name, _make_guard(f"{module_path}.{name}", original))
        yield blocked
    finally:
        for module, name, original in originals:
            setattr(module, name, original)


@contextmanager
def block_payout_writes() -> Iterator[list[str]]:
    """临时禁用出款/状态升级写操作，产出被拦截记录的列表。

    只要任何一个登记的写函数不存在，就抛 :class:`PayoutProtectionConfigError`，
    并在抛出前还原已替换的函数，避免留下「半保护」状态。
    """

    blocked: list[str] = []
    originals: list[tuple[object, str, object]] = []

    def _make_blocker(qualified_name: str):
        async def _blocked(*args, **kwargs):
            blocked.append(qualified_name)
            raise PayoutBlockedError(f"评估模式禁止业务出款：{qualified_name}")

        return _blocked

    try:
        for module_path, names in PAYOUT_WRITES.items():
            try:
                module = importlib.import_module(module_path)
            except ImportError as error:  # fail-closed
                raise PayoutProtectionConfigError(
                    f"出款保护配置失效：无法导入 {module_path}（{error}）"
                ) from error
            for name in names:
                original = getattr(module, name, None)
                if original is None or not callable(original):
                    raise PayoutProtectionConfigError(
                        f"出款保护配置失效：{module_path}.{name} 不存在或不可调用"
                    )
                originals.append((module, name, original))
                setattr(module, name, _make_blocker(f"{module_path}.{name}"))
        yield blocked
    finally:
        for module, name, original in originals:
            setattr(module, name, original)


__all__ = [
    "EvaluationEnvironment",
    "EvaluationEnvironmentError",
    "PAYOUT_WRITES",
    "PayoutBlockedError",
    "PayoutProtectionConfigError",
    "block_payout_writes",
    "require_synthetic_environment",
    "restrict_draft_writes_to_order",
    "verify_evaluation_environment",
    "verify_evaluation_identity",
]
