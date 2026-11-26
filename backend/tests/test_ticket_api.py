import pytest

API_PREFIX = "/api/v1/tickets"


@pytest.mark.asyncio
async def test_create_ticket_api(client, test_token):
    """客户可以通过 API 创建工单。"""

    response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "API 创建工单",
            "description": "通过 HTTP 接口创建的测试工单",
            "priority": "high",
        },
    )

    assert response.status_code == 201

    data = response.json()
    assert data["title"] == "API 创建工单"
    assert data["description"] == "通过 HTTP 接口创建的测试工单"
    assert data["priority"] == "high"
    assert data["status"] == "open"
    assert data["assignee_id"] is None


@pytest.mark.asyncio
async def test_list_tickets_api(client, test_token):
    """客户可以通过 API 查询自己的工单列表。"""

    create_response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "列表查询工单",
            "description": "测试工单列表接口",
        },
    )

    assert create_response.status_code == 201

    response = await client.get(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
    )

    assert response.status_code == 200

    data = response.json()
    assert "items" in data
    assert "total" in data
    assert "page" in data
    assert "page_size" in data
    assert data["total"] >= 1


@pytest.mark.asyncio
async def test_get_ticket_api(client, test_token):
    """客户可以查询自己的工单详情。"""

    create_response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "工单详情测试",
            "description": "测试工单详情接口",
        },
    )

    assert create_response.status_code == 201
    ticket_id = create_response.json()["id"]

    response = await client.get(
        f"{API_PREFIX}/{ticket_id}",
        headers={"Authorization": f"Bearer {test_token}"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == ticket_id


@pytest.mark.asyncio
async def test_create_ticket_without_token(client):
    """未登录用户不能创建工单。"""

    response = await client.post(
        API_PREFIX,
        json={
            "title": "未认证工单",
            "description": "没有 JWT 的请求",
        },
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_customer_cannot_update_ticket_api(
    client,
    test_token,
):
    """客户没有 ticket:update 权限，不能通过 API 修改工单。"""

    create_response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "客户修改权限测试",
            "description": "测试客户更新权限",
        },
    )

    assert create_response.status_code == 201
    ticket_id = create_response.json()["id"]

    response = await client.patch(
        f"{API_PREFIX}/{ticket_id}",
        headers={"Authorization": f"Bearer {test_token}"},
        json={"title": "客户尝试修改"},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_agent_can_update_ticket_api(
    client,
    test_token,
    agent_token,
):
    """客服可以通过 API 修改工单。"""

    create_response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "客服修改测试",
            "description": "测试客服更新接口",
        },
    )

    assert create_response.status_code == 201
    ticket_id = create_response.json()["id"]

    response = await client.patch(
        f"{API_PREFIX}/{ticket_id}",
        headers={"Authorization": f"Bearer {agent_token}"},
        json={"title": "客服修改后的标题"},
    )

    assert response.status_code == 200
    assert response.json()["title"] == "客服修改后的标题"


@pytest.mark.asyncio
async def test_customer_cannot_change_ticket_status_api(
    client,
    test_token,
):
    """客户不能通过 API 修改工单状态。"""

    create_response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "客户状态权限测试",
            "description": "测试客户状态修改权限",
        },
    )

    assert create_response.status_code == 201
    ticket_id = create_response.json()["id"]

    response = await client.patch(
        f"{API_PREFIX}/{ticket_id}/status",
        headers={"Authorization": f"Bearer {test_token}"},
        json={"status": "in_progress"},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_invalid_ticket_data_returns_422(
    client,
    test_token,
):
    """请求数据不符合 Schema 时，API 返回 422。"""

    response = await client.post(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        json={
            "title": "",
            "description": "无效标题",
            "priority": "unknown",
        },
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_invalid_page_parameter_returns_422(
    client,
    test_token,
):
    """分页参数不合法时，API 返回 422。"""

    response = await client.get(
        API_PREFIX,
        headers={"Authorization": f"Bearer {test_token}"},
        params={"page": 0},
    )

    assert response.status_code == 422
