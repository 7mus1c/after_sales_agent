"""浏览器 E2E 的合成数据初始化（可重复执行）。

只允许连接独立的测试数据库：
- 必须显式提供 DATABASE_URL / E2E_DATABASE_URL；
- 若数据库名不含 test/e2e，直接拒绝（fail closed）。

执行：
    DATABASE_URL=postgresql+asyncpg://.../after_sales_agent_e2e \
    uv run python tests/e2e_seed.py --output ../frontend/e2e/.seed.json
"""

import argparse
import asyncio
import json
import os
import uuid
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import select

from app.core.security import hash_password
from app.db.session import AsyncSessionLocal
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


def _require_test_database() -> None:
    url = os.environ.get("E2E_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("缺少 DATABASE_URL / E2E_DATABASE_URL，拒绝初始化。")
    database = url.rsplit("/", 1)[-1].split("?")[0].lower()
    if "test" not in database and "e2e" not in database:
        raise SystemExit(
            f"数据库 {database!r} 不是测试/E2E 库，拒绝写入合成数据。"
        )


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


async def seed(password: str, output: Path) -> None:
    suffix = uuid.uuid4().hex[:8]
    tenant_code = f"e2e-{suffix}"
    other_code = f"e2e-other-{suffix}"

    async with AsyncSessionLocal() as db, db.begin():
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
    _require_test_database()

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

    asyncio.run(seed(password, Path(args.output)))


if __name__ == "__main__":
    main()
