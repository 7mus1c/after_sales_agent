"""生产环境一次性引导脚本：权限目录、默认租户、管理员账号。

用途：全新生产库执行 ``alembic upgrade head`` 后运行一次，创建可登录的
管理员账号（全新库没有任何租户/用户，注册接口依赖已存在的租户）。

用法（容器内或本地 backend 目录）：

    python bootstrap.py \
        --tenant-code prod-company \
        --tenant-name "生产环境" \
        --admin-username admin \
        --admin-email admin@example.com \
        --admin-password "<至少 8 位强密码>"

幂等：权限目录按 code 去重插入；租户 / 角色 / 用户已存在时跳过创建并复用。
安全：不输出密码明文，角色与授权只做增量（不回收既有授权）。
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_role import UserRole
from app.core.security import hash_password

# 平台权限目录：与 app/api 与 app/services 中实际使用的权限码一致。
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

RUN_PERMISSION = "ticket:read"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生产环境引导脚本")
    parser.add_argument("--tenant-code", required=True)
    parser.add_argument("--tenant-name", required=True)
    parser.add_argument("--admin-username", required=True)
    parser.add_argument("--admin-email", required=True)
    parser.add_argument("--admin-password", required=True)
    parser.add_argument(
        "--role-code", default="admin", help="管理员角色 code（默认 admin）"
    )
    return parser.parse_args()


async def bootstrap(
    *,
    tenant_code: str,
    tenant_name: str,
    admin_username: str,
    admin_email: str,
    admin_password: str,
    role_code: str,
) -> None:
    if len(admin_password) < 8:
        raise SystemExit("管理员密码至少 8 位。")

    async with AsyncSessionLocal() as db, db.begin():
        # 1. 权限目录：按 code 去重插入
        existing_codes = {
            code
            for code in await db.scalars(
                select(Permission.code).where(
                    Permission.code.in_([p[0] for p in PERMISSION_CATALOG])
                )
            )
        }
        for code, name in PERMISSION_CATALOG:
            if code not in existing_codes:
                db.add(
                    Permission(
                        name=name,
                        code=code,
                        description=f"{name}（引导脚本创建）",
                    )
                )
        await db.flush()

        # 2. 租户：存在则复用
        tenant = await db.scalar(select(Tenant).where(Tenant.code == tenant_code))
        if tenant is None:
            tenant = Tenant(name=tenant_name, code=tenant_code, is_active=True)
            db.add(tenant)
            await db.flush()
            print(f"租户已创建：{tenant_code}")

        # 3. 管理员角色：存在则复用
        role = await db.scalar(
            select(Role).where(Role.tenant_id == tenant.id, Role.code == role_code)
        )
        if role is None:
            role = Role(
                tenant_id=tenant.id,
                name="管理员",
                code=role_code,
                description="引导脚本创建的初始管理员角色",
                is_system=True,
            )
            db.add(role)
            await db.flush()
            print(f"角色已创建：{role_code}")

        # 4. 角色授权（增量）：当前拥有 ticket:read 之外不足全部权限则补齐
        permission_map = {
            code: pid
            for code, pid in await db.execute(
                select(Permission.code, Permission.id).where(
                    Permission.code.in_([p[0] for p in PERMISSION_CATALOG])
                )
            )
        }
        existing_role_permissions = set(
            await db.scalars(
                select(RolePermission.permission_id).where(
                    RolePermission.role_id == role.id
                )
            )
        )
        for code, permission_id in permission_map.items():
            if permission_id not in existing_role_permissions:
                db.add(RolePermission(role_id=role.id, permission_id=permission_id))

        # 5. 管理员用户：存在则复用（不重置密码）
        user = await db.scalar(
            select(User).where(
                User.tenant_id == tenant.id, User.username == admin_username
            )
        )
        if user is None:
            user = User(
                tenant_id=tenant.id,
                username=admin_username,
                email=admin_email,
                password=hash_password(admin_password),
                is_active=True,
            )
            db.add(user)
            await db.flush()
            print(f"管理员已创建：{admin_username}")
        else:
            print(f"管理员已存在，跳过创建：{admin_username}")

        # 6. 用户角色绑定（增量）
        has_role = (
            await db.scalar(
                select(UserRole.user_id).where(
                    UserRole.tenant_id == tenant.id,
                    UserRole.user_id == user.id,
                    UserRole.role_id == role.id,
                )
            )
        ) is not None
        if not has_role:
            db.add(
                UserRole(
                    tenant_id=tenant.id,
                    user_id=user.id,
                    role_id=role.id,
                )
            )

    print("引导完成：权限目录、租户、管理员角色与账号均已就绪。")


def main() -> None:
    args = _parse_args()
    # 显式提示当前连接的数据库，避免误操作
    print(f"目标数据库：{settings.DATABASE_URL.rsplit('@', 1)[-1]}")
    asyncio.run(
        bootstrap(
            tenant_code=args.tenant_code,
            tenant_name=args.tenant_name,
            admin_username=args.admin_username,
            admin_email=args.admin_email,
            admin_password=args.admin_password,
            role_code=args.role_code,
        )
    )


if __name__ == "__main__":
    main()
