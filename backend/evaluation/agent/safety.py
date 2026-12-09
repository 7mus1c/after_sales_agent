"""Agent 评估的业务安全边界。

评估走的是生产执行链路，而链路上挂着会改业务状态的高风险工具。安全边界
分三层，全部 fail-closed：

1. 运行期写隔离：由 :mod:`app.core.evaluation_write_guard` 的上下文变量
   实现（只允许对合成订单建草稿、禁止出款），不做进程级函数替换，因此
   不会污染并发的正常业务请求；
2. 便宜的前置校验:func:`require_synthetic_environment`：真实模式必须显式
   提供合成租户/用户/订单，且审批开关必须打开；
3. 数据库级环境校验 :func:`verify_evaluation_environment`：真实模式必须
   连到**精确白名单**里的评估库，且租户/用户/订单真实存在并归属一致，
   租户 code 与订单号必须命中明确前缀或显式白名单。

任何一项不满足都会在创建 Run、执行 Agent 或写入业务数据**之前**直接失败。
报告里的 ``synthetic`` 字段只来自这里得到的真实校验结果，不会无条件为 True。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import text

from app.core.config import settings
from app.models.order import Order
from app.models.tenant import Tenant
from app.models.user import User

# 默认前缀：必须从开头匹配，避免「名字里恰好含 eval/test」就通过。
DEFAULT_TENANT_PREFIXES: tuple[str, ...] = ("pytest-", "eval-")
DEFAULT_ORDER_PREFIXES: tuple[str, ...] = ("EVAL-", "eval-")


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


def _prefixes(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    values = _split(raw)
    return values or default


def _allowlist_hit(
    candidates: tuple[str | None, ...], raw: str | None
) -> bool:
    allowed = set(_split(raw))
    if not allowed:
        return False
    return any(
        candidate is not None and candidate in allowed for candidate in candidates
    )


def is_allowed_evaluation_database(
    database: str | None, raw_allowlist: str | None = None
) -> bool:
    """数据库准入：必须精确命中白名单，白名单为空时一律拒绝。

    不再使用子串匹配——``after_sales_prod_test``、``production-eval-backup``
    这类名字不会因为包含 test/eval 而通过。
    """

    allowlist = (
        settings.AGENT_EVAL_DATABASE_ALLOWLIST
        if raw_allowlist is None
        else raw_allowlist
    )
    allowed = set(_split(allowlist))
    return database is not None and database in allowed


def is_synthetic_tenant(
    code: str | None,
    *,
    tenant_id: UUID | str | None = None,
    raw_prefixes: str | None = None,
    raw_allowlist: str | None = None,
) -> bool:
    """合成租户准入：code 命中明确前缀，或在显式白名单里（code / ID）。"""

    if not code:
        return False
    prefixes = _prefixes(
        settings.AGENT_EVAL_TENANT_MARKERS
        if raw_prefixes is None
        else raw_prefixes,
        DEFAULT_TENANT_PREFIXES,
    )
    if any(code.startswith(prefix) for prefix in prefixes):
        return True
    allowlist = (
        settings.AGENT_EVAL_TENANT_ALLOWLIST
        if raw_allowlist is None
        else raw_allowlist
    )
    return _allowlist_hit(
        (code, None if tenant_id is None else str(tenant_id)), allowlist
    )


def is_synthetic_order(
    order_no: str | None,
    *,
    order_id: UUID | str | None = None,
    raw_prefixes: str | None = None,
    raw_allowlist: str | None = None,
) -> bool:
    """合成订单准入：order_no 命中明确前缀，或在显式白名单里（单号 / ID）。"""

    if not order_no:
        return False
    prefixes = _prefixes(
        settings.AGENT_EVAL_ORDER_MARKERS
        if raw_prefixes is None
        else raw_prefixes,
        DEFAULT_ORDER_PREFIXES,
    )
    if any(order_no.startswith(prefix) for prefix in prefixes):
        return True
    allowlist = (
        settings.AGENT_EVAL_ORDER_ALLOWLIST
        if raw_allowlist is None
        else raw_allowlist
    )
    return _allowlist_hit(
        (order_no, None if order_id is None else str(order_id)), allowlist
    )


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
    ok = is_allowed_evaluation_database(database)
    reason = (
        None
        if ok
        else f"当前数据库 {database} 不在评估数据库白名单 "
        "AGENT_EVAL_DATABASE_ALLOWLIST 内（精确匹配，仅允许逗号分隔的库名）"
    )
    return ok, database, reason


async def _check_tenant(db, tenant_id: UUID | None) -> tuple[bool, str | None]:
    tenant = await db.get(Tenant, tenant_id) if tenant_id is not None else None
    ok = (
        tenant is not None
        and bool(tenant.is_active)
        and is_synthetic_tenant(tenant.code, tenant_id=tenant.id)
    )
    reason = (
        None
        if ok
        else "租户不是合成评估租户（不存在、已禁用，或 code 未命中 "
        "AGENT_EVAL_TENANT_MARKERS 前缀 / AGENT_EVAL_TENANT_ALLOWLIST）"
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
        and is_synthetic_order(order.order_no, order_id=order.id)
    )
    reason = (
        None
        if ok
        else "订单不是合成评估订单（不存在、不属于该租户/用户，或 order_no 未命中 "
        "AGENT_EVAL_ORDER_MARKERS 前缀 / AGENT_EVAL_ORDER_ALLOWLIST）"
    )
    return ok, reason


__all__ = [
    "DEFAULT_ORDER_PREFIXES",
    "DEFAULT_TENANT_PREFIXES",
    "EvaluationEnvironment",
    "EvaluationEnvironmentError",
    "is_allowed_evaluation_database",
    "is_synthetic_order",
    "is_synthetic_tenant",
    "require_synthetic_environment",
    "verify_evaluation_environment",
    "verify_evaluation_identity",
]
