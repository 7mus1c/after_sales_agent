"""浏览器 E2E 的合成数据初始化（可重复执行）。

只允许连接明确允许的本地隔离测试数据库：
- 必须显式提供 DATABASE_URL / E2E_DATABASE_URL；
- 两者同时存在时必须完全一致；
- 校验使用的 URL 与实际创建引擎使用的 URL 必须是同一个；
- 只接受 loopback 主机 + 明确允许的测试库名，不依赖“库名含 test/e2e”。

执行：
    DATABASE_URL=postgresql+asyncpg://.../after_sales_agent_e2e \
    uv run python tests/e2e_seed.py --output ../frontend/e2e/.seed.json
"""

import argparse
import asyncio
import json
import os
import uuid
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.security import hash_password
from app.models.order import Order, OrderItem
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_role import UserRole

PERMISSION_CATALOG: list[tuple[str, str]] = [
    ("ticket:read", "查看工单"),
    ("ticket:create", "创建工单"),
    ("ticket:update", "更新工单"),
    ("ticket:delete", "删除工单"),
    ("order:read", "查询订单"),
    ("refund:read", "查看退款"),
    ("refund:create", "发起退款"),
    ("exchange:read", "查看换货"),
    ("exchange:create", "发起换货"),
    ("complaint:read", "查看投诉"),
    ("complaint:create", "发起投诉"),
    ("complaint:update", "处理投诉"),
    ("agent:approve", "审批 Agent 高风险操作"),
    ("agent:trace", "查看 Agent Trace"),
    ("audit:read", "查看审计日志"),
    ("knowledge:read", "读取知识库"),
    ("knowledge:manage", "管理知识库"),
]

CUSTOMER_PERMISSIONS = [
    "ticket:read",
    "ticket:create",
    "order:read",
    "refund:read",
    "refund:create",
    "exchange:read",
    "exchange:create",
    "complaint:read",
    "complaint:create",
    "knowledge:read",
    "agent:trace",
]

# 普通客服：可以处理工单，但没有 agent:approve（主管审批权限）。
AGENT_PERMISSIONS = [
    *CUSTOMER_PERMISSIONS,
    "ticket:update",
    "complaint:update",
]

SUPERVISOR_PERMISSIONS = [code for code, _ in PERMISSION_CATALOG]


class SeedConfigurationError(RuntimeError):
    """种子数据的数据库配置不安全或不一致。"""


# 明确允许的隔离测试库：不接受“名字里恰好含 test/e2e”的任意库。
ALLOWED_DATABASE_NAMES = frozenset(
    {
        "after_sales_agent_test",
        "after_sales_agent_e2e",
    }
)
ALLOWED_DATABASE_PREFIXES = ("after_sales_agent_test_", "after_sales_agent_e2e_")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_DRIVER = "postgresql+asyncpg"

SessionFactory = Callable[[], AsyncSession]


def resolve_database_url(env: Mapping[str, str] | None = None) -> str:
    """解析并校验种子数据库 URL。

    - DATABASE_URL 与 E2E_DATABASE_URL 同时存在时必须完全一致；
    - 只返回一个 URL，调用方必须用这个 URL 创建数据库引擎；
    - 校验失败时抛出异常，不会建立任何数据库连接。
    """

    source = os.environ if env is None else env
    database_url = (source.get("DATABASE_URL") or "").strip()
    e2e_database_url = (source.get("E2E_DATABASE_URL") or "").strip()

    if not database_url and not e2e_database_url:
        raise SeedConfigurationError(
            "缺少 DATABASE_URL / E2E_DATABASE_URL，拒绝初始化种子数据。"
        )
    if database_url and e2e_database_url and database_url != e2e_database_url:
        raise SeedConfigurationError(
            "DATABASE_URL 与 E2E_DATABASE_URL 指向不同数据库，"
            "拒绝初始化，避免校验一个库却写入另一个库。"
        )

    url = e2e_database_url or database_url
    validate_isolated_database_url(url)
    return url


def validate_isolated_database_url(database_url: str) -> None:
    """只允许 loopback 主机 + 明确允许的测试数据库名。"""

    try:
        url = make_url(database_url)
    except Exception as exc:  # noqa: BLE001 - 统一转换为配置错误
        raise SeedConfigurationError(f"数据库 URL 无法解析：{exc}") from exc

    if url.drivername != ALLOWED_DRIVER:
        raise SeedConfigurationError(
            f"数据库驱动 {url.drivername!r} 不受支持，只允许 {ALLOWED_DRIVER}。"
        )
    if url.host is None or url.host.lower() not in LOOPBACK_HOSTS:
        raise SeedConfigurationError(
            f"数据库主机 {url.host!r} 不是本地隔离测试主机（只允许 loopback）。"
        )

    database = (url.database or "").lower()
    allowed = database in ALLOWED_DATABASE_NAMES or database.startswith(
        ALLOWED_DATABASE_PREFIXES
    )
    if not allowed:
        raise SeedConfigurationError(
            f"数据库 {database!r} 不在明确允许的测试库清单内，拒绝写入。"
        )


def create_seed_session_factory(database_url: str) -> tuple[SessionFactory, AsyncEngine]:
    """使用与校验完全相同的 URL 创建独立引擎；返回 (sessionmaker, engine)。"""

    validate_isolated_database_url(database_url)
    engine = create_async_engine(database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return factory, engine


async def _ensure_permissions(db) -> dict[str, Permission]:
    existing = {
        permission.code: permission
        for permission in await db.scalars(
            select(Permission).where(
                Permission.code.in_([code for code, _ in PERMISSION_CATALOG])
            )
        )
    }
    for code, name in PERMISSION_CATALOG:
        if code not in existing:
            permission = Permission(name=name, code=code)
            db.add(permission)
            await db.flush()
            existing[code] = permission
    return existing


async def _create_role(db, tenant_id, name, code, permissions, catalog) -> Role:
    role = Role(tenant_id=tenant_id, name=name, code=code, is_system=True)
    db.add(role)
    await db.flush()
    for code_name in permissions:
        db.add(
            RolePermission(
                role_id=role.id, permission_id=catalog[code_name].id
            )
        )
    return role


async def _create_user(db, tenant_id, username, password) -> User:
    user = User(
        tenant_id=tenant_id,
        username=username,
        email=f"{username}@e2e.example.com",
        password=hash_password(password),
        is_active=True,
    )
    db.add(user)
    await db.flush()
    return user


async def seed(
    password: str,
    output: Path,
    *,
    database_url: str,
    session_factory: SessionFactory | None = None,
) -> None:
    """写入合成数据。

    连接配置必须显式传入；校验与执行使用同一个 database_url。
    测试可注入 session_factory，此时不会创建真实连接。
    """

    validate_isolated_database_url(database_url)

    engine: AsyncEngine | None = None
    factory = session_factory
    if factory is None:
        factory, engine = create_seed_session_factory(database_url)

    try:
        await _seed_with_factory(password, output, factory)
    finally:
        if engine is not None:
            await engine.dispose()


async def _seed_with_factory(
    password: str, output: Path, session_factory: SessionFactory
) -> None:
    suffix = uuid.uuid4().hex[:8]
    tenant_code = f"e2e-{suffix}"
    other_code = f"e2e-other-{suffix}"

    async with session_factory() as db, db.begin():
        catalog = await _ensure_permissions(db)

        tenant = Tenant(name="E2E 合成企业", code=tenant_code)
        other_tenant = Tenant(name="E2E 其他企业", code=other_code)
        db.add_all([tenant, other_tenant])
        await db.flush()

        customer_role = await _create_role(
            db, tenant.id, "客户", "customer", CUSTOMER_PERMISSIONS, catalog
        )
        agent_role = await _create_role(
            db, tenant.id, "普通客服", "agent", AGENT_PERMISSIONS, catalog
        )
        supervisor_role = await _create_role(
            db, tenant.id, "主管", "supervisor", SUPERVISOR_PERMISSIONS, catalog
        )
        other_role = await _create_role(
            db,
            other_tenant.id,
            "其他租户客户",
            "customer",
            CUSTOMER_PERMISSIONS,
            catalog,
        )

        customer = await _create_user(db, tenant.id, "e2e_customer", password)
        agent = await _create_user(db, tenant.id, "e2e_agent", password)
        supervisor = await _create_user(db, tenant.id, "e2e_supervisor", password)
        other_user = await _create_user(db, other_tenant.id, "e2e_other", password)

        for user, role in (
            (customer, customer_role),
            (agent, agent_role),
            (supervisor, supervisor_role),
            (other_user, other_role),
        ):
            db.add(UserRole(tenant_id=user.tenant_id, user_id=user.id, role_id=role.id))

        order_no = f"E2E-{suffix.upper()}"
        order = Order(
            tenant_id=tenant.id,
            user_id=customer.id,
            order_no=order_no,
            status="paid",
            currency="CNY",
            total_amount=Decimal("100.00"),
        )
        db.add(order)
        await db.flush()
        db.add(
            OrderItem(
                tenant_id=tenant.id,
                order_id=order.id,
                product_id="PROD-E2E-1",
                sku="SKU-E2E-1",
                name="E2E 合成商品",
                quantity=1,
                unit_price=Decimal("100.00"),
            )
        )

        payload = {
            "tenant_code": tenant_code,
            "other_tenant_code": other_code,
            "password": password,
            "customer": "e2e_customer",
            "agent": "e2e_agent",
            "supervisor": "e2e_supervisor",
            "other": "e2e_other",
            "order_id": str(order.id),
            "order_no": order_no,
        }

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(f"E2E 合成数据已写入 {output}")


def main() -> None:
    load_dotenv()

    try:
        database_url = resolve_database_url()
    except SeedConfigurationError as exc:
        raise SystemExit(str(exc)) from exc

    parser = argparse.ArgumentParser(description="初始化浏览器 E2E 合成数据")
    parser.add_argument(
        "--output",
        default="../frontend/e2e/.seed.json",
        help="种子结果 JSON 输出路径",
    )
    args = parser.parse_args()

    password = os.environ.get("E2E_PASSWORD", "E2ePassw0rd!")
    if len(password) < 8:
        raise SystemExit("E2E_PASSWORD 至少 8 位。")

    asyncio.run(
        seed(password, Path(args.output), database_url=database_url)
    )


if __name__ == "__main__":
    main()
