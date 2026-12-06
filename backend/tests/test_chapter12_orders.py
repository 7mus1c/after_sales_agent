"""第十二章：订单查询与物流 Adapter 集成测试（真实 PostgreSQL）。"""

import uuid

from app.adapters.logistics import (
    FakeLogisticsAdapter,
    LogisticsUnavailable,
    normalize_logistics_status,
)
from app.services import order_service
from tests.fixtures.database import TestSessionLocal

ORDERS_URL = "/api/v1/orders"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _create_order(tenant_id, user_id, order_no: str):
    async with TestSessionLocal() as db:
        return await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[
                {
                    "product_id": "p-100",
                    "sku": "SKU-100",
                    "name": "陶瓷杯",
                    "quantity": 2,
                    "unit_price": "19.99",
                }
            ],
        )


async def test_order_tenant_and_user_isolation(test_tenant, test_user):
    other_tenant = uuid.uuid4()
    order = await _create_order(test_tenant["id"], test_user["id"], "SO-ISO-1")

    async with TestSessionLocal() as db:
        # 跨租户查询视为不存在
        try:
            await order_service.get_order(
                db,
                tenant_id=other_tenant,
                user_id=test_user["id"],
                order_id=order.id,
            )
            raise AssertionError("跨租户查询不应成功")
        except ValueError as exc:
            assert "订单不存在" in str(exc)

        # 同租户其他用户无权访问
        try:
            await order_service.get_order(
                db,
                tenant_id=test_tenant["id"],
                user_id=uuid.uuid4(),
                order_id=order.id,
            )
            raise AssertionError("跨用户查询不应成功")
        except PermissionError:
            pass

        # 本人可以查询，且金额是 Decimal
        fetched = await order_service.get_order(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            order_id=order.id,
        )
        assert str(fetched.total_amount) == "39.98"


async def test_logistics_status_mapping_and_unknown_handling():
    # 大小写、别名与未知状态都必须标准化，未知状态不得猜测为终态。
    assert normalize_logistics_status("SIGNED")[0] == "delivered"
    assert normalize_logistics_status("in_transit")[0] == "in_transit"
    assert normalize_logistics_status("some_new_status_v9") == ("unknown", False)
    assert normalize_logistics_status(None) == ("unknown", False)

    adapter = FakeLogisticsAdapter()
    info = await adapter.query(tenant_id=uuid.uuid4(), order_no="SO-1003")
    assert info.status == "unknown"
    assert info.status_recognized is False
    assert info.raw_status == "some_new_status_v9"

    missing = await adapter.query(tenant_id=uuid.uuid4(), order_no="SO-NOT-EXIST")
    assert missing.status == "unknown"
    assert missing.tracking_no is None


async def test_logistics_provider_error_is_wrapped(test_tenant, test_user):
    order = await _create_order(test_tenant["id"], test_user["id"], "SO-ERR-1")
    async with TestSessionLocal() as db:
        failing = FakeLogisticsAdapter({"__provider_error__": True})
        try:
            await order_service.query_logistics(
                db,
                tenant_id=test_tenant["id"],
                user_id=test_user["id"],
                order_id=order.id,
                adapter=failing,
            )
            raise AssertionError("供应商异常不应静默成功")
        except LogisticsUnavailable as exc:
            assert "物流供应商暂时不可用" in str(exc)


async def test_order_api_list_detail_and_logistics(client, test_token, test_user):
    order = await _create_order(test_user["tenant_id"], test_user["id"], "SO-API-1")

    listing = await client.get(ORDERS_URL, headers=_auth(test_token))
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    assert payload["total"] == 1
    assert payload["items"][0]["order_no"] == "SO-API-1"
    assert payload["items"][0]["items"][0]["sku"] == "SKU-100"

    detail = await client.get(
        f"{ORDERS_URL}/{order.id}", headers=_auth(test_token)
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["total_amount"] == "39.98"

    logistics = await client.get(
        f"{ORDERS_URL}/{order.id}/logistics", headers=_auth(test_token)
    )
    assert logistics.status_code == 200, logistics.text
    assert logistics.json()["status"] == "unknown"
    assert logistics.json()["status_recognized"] is False


async def test_order_api_hides_other_users_order(client, agent_token, test_user):
    order = await _create_order(test_user["tenant_id"], test_user["id"], "SO-API-2")
    response = await client.get(
        f"{ORDERS_URL}/{order.id}", headers=_auth(agent_token)
    )
    # 客服不是订单所有者：按用户维度的权限检查返回 403。
    assert response.status_code == 403
