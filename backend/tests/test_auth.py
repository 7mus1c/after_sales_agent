from datetime import UTC, datetime, timedelta

import jwt
import pytest
from app.core.config import settings
from app.models.user import User

from tests.fixtures.database import TestSessionLocal


@pytest.mark.asyncio
async def test_me_with_valid_token(client, test_user, test_token):
    """测试使用有效令牌获取用户信息"""
    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": f"Bearer {test_token}"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["id"] == str(test_user["id"])
    assert data["tenant_id"] == str(test_user["tenant_id"])
    assert data["username"] == test_user["username"]


@pytest.mark.asyncio
async def test_me_with_invalid_token(client):
    """测试使用无效令牌获取用户信息"""
    # 尝试使用无效令牌令牌获取用户信息
    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": "Bearer invalid-token"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_with_tampered_token(client, test_token):
    """测试使用篡改令牌获取用户信息"""

    # 尝试使用篡改令牌令牌获取用户信息
    tampered_token = test_token[:-5] + "abcde"

    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": f"Bearer {tampered_token}"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_with_expired_token(client, test_user):
    expired_time = datetime.now(UTC) - timedelta(minutes=10)

    payload = {
        "sub": str(test_user["id"]),
        "tenant_id": str(test_user["tenant_id"]),
        "exp": expired_time,
    }

    expired_token = jwt.encode(
        payload,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )

    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": f"Bearer {expired_token}"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_register_success(client, test_tenant):
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "tenant_code": test_tenant["code"],
            "username": "register_test",
            "email": "register_test@example.com",
            "password": "TestPassword123",
        },
    )

    assert response.status_code == 201

    data = response.json()

    assert data["username"] == "register_test"
    assert data["email"] == "register_test@example.com"
    assert data["tenant_id"] == str(test_tenant["id"])
    assert data["is_active"] is True

    # 确认响应没有泄露密码
    assert "password" not in data


@pytest.mark.asyncio
async def test_register_duplicate_username(client, test_tenant):
    """
    测试使用重复用户名和邮箱注册。
    应该返回 400 或者 409 状态码。
    """
    payload = {
        "tenant_code": test_tenant["code"],
        "username": "duplicate_test",
        "email": "duplicate_test@example.com",
        "password": "TestPassword123",
    }

    # 第一次注册：应该成功
    first_response = await client.post(
        "/api/v1/auth/register",
        json=payload,
    )

    assert first_response.status_code == 201

    # 第二次使用相同用户名和邮箱注册：应该失败
    second_response = await client.post(
        "/api/v1/auth/register",
        json=payload,
    )

    assert second_response.status_code in (400, 409)


@pytest.mark.asyncio
async def test_login_success(client, test_user):
    """测试登录成功"""

    response = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_code": test_user["tenant_code"],
            "username": test_user["username"],
            "password": "TestPassword123",
        },
    )

    assert response.status_code == 200

    data = response.json()

    assert "access_token" in data
    assert data["token_type"] == "bearer"
    assert len(data["access_token"]) > 0


@pytest.mark.asyncio
async def test_login_with_wrong_password(client, test_user):
    """测试登录失败：密码错误"""
    response = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_code": test_user["tenant_code"],
            "username": test_user["username"],
            "password": "WrongPassword123",
        },
    )

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_password_is_hashed(test_user):
    """测试密码是否被哈希存储"""
    async with TestSessionLocal() as db:
        user = await db.get(User, test_user["id"])

        assert user is not None
        assert user.password != "TestPassword123"
        assert user.password.startswith("$argon2")


@pytest.mark.asyncio
async def test_ticket_read_with_permission(client, test_token):
    """测试使用有效令牌读取工单权限"""
    response = await client.get(
        "/api/v1/users/test-ticket-read",
        headers={
            "Authorization": f"Bearer {test_token}",
        },
    )

    assert response.status_code == 200
    assert response.json()["permission"] == "ticket:read"


@pytest.mark.asyncio
async def test_ticket_delete_without_permission(client, test_token):
    """测试用户没有工单删除权限时，接口拒绝访问。"""

    response = await client.get(
        "/api/v1/users/test-ticket-delete",
        headers={
            "Authorization": f"Bearer {test_token}",
        },
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_me_with_wrong_tenant_id(client, test_user):
    """测试 Token 中的租户 ID 与用户实际租户不一致时，拒绝访问。"""

    payload = {
        "sub": str(test_user["id"]),
        # 使用一个不存在的租户 ID
        "tenant_id": "00000000-0000-0000-0000-000000000000",
        "exp": datetime.now(UTC) + timedelta(minutes=10),
    }

    wrong_tenant_token = jwt.encode(
        payload,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )

    response = await client.get(
        "/api/v1/users/me",
        headers={
            "Authorization": f"Bearer {wrong_tenant_token}",
        },
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_with_inactive_user(client, test_user, test_token):
    """测试用户被停用后，原 Token 不能继续访问。"""

    async with TestSessionLocal() as db:
        user = await db.get(User, test_user["id"])
        user.is_active = False
        await db.commit()

    response = await client.get(
        "/api/v1/users/me",
        headers={
            "Authorization": f"Bearer {test_token}",
        },
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_with_inactive_tenant(client, test_user, test_token):
    """测试租户被停用后，该租户用户的原 Token 不能继续访问。"""

    from app.models.tenant import Tenant

    async with TestSessionLocal() as db:
        tenant = await db.get(Tenant, test_user["tenant_id"])
        tenant.is_active = False
        await db.commit()

    response = await client.get(
        "/api/v1/users/me",
        headers={
            "Authorization": f"Bearer {test_token}",
        },
    )

    assert response.status_code == 401
