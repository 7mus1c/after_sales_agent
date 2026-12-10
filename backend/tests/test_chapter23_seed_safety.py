"""8.23 修复：E2E Seed 数据库连接安全测试。

目标：校验使用的 URL 与实际写入使用的连接配置完全一致，
且只允许明确的本地隔离测试库；任何校验失败都不得产生数据库写入。
"""

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.models.order import Order, OrderItem
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_role import UserRole
from tests import e2e_seed
from tests.e2e_seed import (
    SeedConfigurationError,
    resolve_database_url,
    seed,
    validate_isolated_database_url,
)

PROD_URL = "postgresql+asyncpg://app:secret@prod-db.example.com:5432/after_sales_agent"
TEST_URL = "postgresql+asyncpg://e2e:e2e_password@127.0.0.1:55434/after_sales_agent_e2e"
TEST_URL_ALT = "postgresql+asyncpg://e2e:e2e_password@127.0.0.1:55434/after_sales_agent_test"


class _FactorySpy:
    def __init__(self) -> None:
        self.called = False

    def __call__(self):  # pragma: no cover - 失败路径不应调用
        self.called = True
        raise AssertionError("配置校验失败时不允许建立数据库会话")


@pytest.mark.parametrize(
    ("database_url", "e2e_database_url"),
    [
        (PROD_URL, TEST_URL),
        (TEST_URL, PROD_URL),
        (TEST_URL, TEST_URL_ALT),
    ],
)
def test_resolve_rejects_mismatched_or_unsafe_urls(database_url, e2e_database_url):
    with pytest.raises(SeedConfigurationError):
        resolve_database_url(
            {"DATABASE_URL": database_url, "E2E_DATABASE_URL": e2e_database_url}
        )


def test_resolve_rejects_missing_urls():
    with pytest.raises(SeedConfigurationError):
        resolve_database_url({})


def test_resolve_accepts_identical_urls():
    assert (
        resolve_database_url(
            {"DATABASE_URL": TEST_URL, "E2E_DATABASE_URL": TEST_URL}
        )
        == TEST_URL
    )


def test_resolve_accepts_single_e2e_url():
    assert resolve_database_url({"E2E_DATABASE_URL": TEST_URL}) == TEST_URL


@pytest.mark.parametrize(
    "database_url",
    [
        # 名字含 test，但主机不是 loopback
        "postgresql+asyncpg://app:secret@prod-db.example.com:5432/after_sales_agent_test",
        # 本地主机，但库名不在明确允许清单
        "postgresql+asyncpg://app:secret@127.0.0.1:5432/after_sales_agent",
        "postgresql+asyncpg://app:secret@127.0.0.1:5432/postgres",
        # 不支持的驱动
        "postgresql://app:secret@127.0.0.1:5432/after_sales_agent_test",
        # 无主机（Unix socket 等）
        "postgresql+asyncpg:///after_sales_agent_test",
    ],
)
def test_isolated_database_validation_rejects_unsafe_targets(database_url):
    with pytest.raises(SeedConfigurationError):
        validate_isolated_database_url(database_url)


@pytest.mark.parametrize("database_url", [TEST_URL, TEST_URL_ALT])
def test_isolated_database_validation_accepts_allowlisted_targets(database_url):
    validate_isolated_database_url(database_url)


@pytest.mark.asyncio
async def test_invalid_seed_config_makes_no_database_calls(tmp_path: Path):
    """校验失败必须发生在建立会话之前，且不产生输出文件。"""

    spy = _FactorySpy()
    output = tmp_path / "seed.json"

    with pytest.raises(SeedConfigurationError):
        resolve_database_url({"DATABASE_URL": PROD_URL, "E2E_DATABASE_URL": TEST_URL})

    with pytest.raises(SeedConfigurationError):
        await seed(
            "E2ePassw0rd!",
            output,
            database_url=PROD_URL,
            session_factory=spy,
        )

    assert spy.called is False
    assert output.exists() is False


@pytest.mark.asyncio
async def test_seed_writes_to_the_allowlisted_test_database(tmp_path: Path):
    """合法的隔离测试库可以正常初始化，并使用同一个 URL 写入。"""

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("未配置 DATABASE_URL")

    validate_isolated_database_url(database_url)

    output = tmp_path / "seed.json"
    await seed("E2ePassw0rd!", output, database_url=database_url)

    payload = json.loads(output.read_text("utf-8"))
    tenant_code = payload["tenant_code"]
    other_code = payload["other_tenant_code"]

    factory, engine = e2e_seed.create_seed_session_factory(database_url)
    try:
        async with factory() as db:
            tenant = await db.scalar(
                select(Tenant).where(Tenant.code == tenant_code)
            )
            other = await db.scalar(
                select(Tenant).where(Tenant.code == other_code)
            )
            assert tenant is not None and other is not None

            users = (
                await db.scalars(
                    select(User).where(User.tenant_id.in_([tenant.id, other.id]))
                )
            ).all()
            assert {user.username for user in users} == {
                "e2e_customer",
                "e2e_agent",
                "e2e_supervisor",
                "e2e_other",
            }

            order = await db.scalar(
                select(Order).where(Order.order_no == payload["order_no"])
            )
            assert order is not None
            assert order.tenant_id == tenant.id
            assert str(order.id) == payload["order_id"]

            customer = await db.scalar(
                select(User).where(
                    User.tenant_id == tenant.id, User.username == "e2e_customer"
                )
            )
            assert customer is not None
            assert order.user_id == customer.id

            # 清理本次种子数据，保证测试可重复
            tenant_ids = [tenant.id, other.id]
            await db.execute(
                delete(OrderItem).where(OrderItem.tenant_id.in_(tenant_ids))
            )
            await db.execute(delete(Order).where(Order.tenant_id.in_(tenant_ids)))
            await db.execute(
                delete(UserRole).where(UserRole.tenant_id.in_(tenant_ids))
            )
            role_ids = (
                await db.scalars(
                    select(Role.id).where(Role.tenant_id.in_(tenant_ids))
                )
            ).all()
            if role_ids:
                await db.execute(
                    delete(RolePermission).where(
                        RolePermission.role_id.in_(role_ids)
                    )
                )
            await db.execute(delete(User).where(User.tenant_id.in_(tenant_ids)))
            await db.execute(delete(Role).where(Role.tenant_id.in_(tenant_ids)))
            await db.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
            await db.commit()

        # 清理后不可再查到
        async with factory() as db:
            remaining = await db.scalar(
                select(Tenant).where(Tenant.code == tenant_code)
            )
            assert remaining is None
    finally:
        await engine.dispose()


def test_session_factory_uses_resolved_url(monkeypatch):
    """引擎必须使用校验通过的同一个 URL，而不是另读环境变量。"""

    captured: dict[str, str] = {}

    def fake_create_engine(url, **_kwargs):
        captured["url"] = url

        class _Engine:
            async def dispose(self):
                return None

        return _Engine()

    monkeypatch.setattr(e2e_seed, "create_async_engine", fake_create_engine)
    factory, engine = e2e_seed.create_seed_session_factory(TEST_URL)

    assert captured["url"] == TEST_URL
    assert factory is not None and engine is not None

