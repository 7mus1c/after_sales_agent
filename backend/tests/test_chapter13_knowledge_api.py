"""第十三章：知识库 HTTP API 测试。

覆盖上传、列表、详情、下载、版本、归档、权限与跨租户隔离。
上传只验证「已保存并排队」，不假定 Embedding 已完成。
"""

import uuid

import pytest
from sqlalchemy import select

from app.core.security import create_access_token
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_role import UserRole
from tests.fixtures.database import TestSessionLocal

POLICY_TEXT = (
    "退款政策\n\n"
    "商品签收后 7 天内支持无理由退货，退款在 3 个工作日内原路退回。\n"
    "换货政策\n\n"
    "质量问题请在签收后 15 天内申请换货。\n"
)


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create_tenant_user(prefix: str, permissions: list[str]) -> dict:
    """创建指定权限集合的租户用户，返回 token 与标识。"""

    async with TestSessionLocal() as db:
        tenant = Tenant(name=f"知识库 API-{prefix}", code=f"kbapi-{prefix}-{uuid.uuid4().hex[:8]}")
        db.add(tenant)
        await db.flush()
        role = Role(tenant_id=tenant.id, name=f"角色-{prefix}", code="api_role")
        db.add(role)
        await db.flush()
        for code in permissions:
            permission = await db.scalar(select(Permission).where(Permission.code == code))
            if permission is None:
                permission = Permission(name=code, code=code)
                db.add(permission)
                await db.flush()
            db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        user = User(
            tenant_id=tenant.id,
            username=f"api_{prefix}",
            email=f"api_{prefix}@example.com",
            password="not-used",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        await db.commit()
        token = create_access_token(
            user_id=str(user.id), tenant_id=str(tenant.id)
        )
    return {"tenant_id": tenant.id, "user_id": user.id, "token": token}


@pytest.fixture
def api_storage(monkeypatch, tmp_path):
    """把 API 的文件存储指向临时目录，避免污染仓库。"""

    from app.api.v1 import knowledge as knowledge_api
    from app.knowledge.storage import LocalFileStorage

    storage = LocalFileStorage(tmp_path / "knowledge-api")
    monkeypatch.setattr(knowledge_api, "get_storage", lambda: storage)
    return storage


async def _upload(client, token, *, filename="policy.txt", content=POLICY_TEXT, title="售后政策"):
    return await client.post(
        "/api/v1/knowledge/documents",
        headers=_headers(token),
        data={"title": title, "category": "policy", "description": "测试文档"},
        files={"file": (filename, content.encode("utf-8"), "text/plain")},
    )


async def test_upload_list_detail_download(
    client, test_agent, test_user, agent_token, test_token, api_storage
):
    """完整 HTTP 链路：上传 → 列表 → 详情 → 下载。"""

    response = await _upload(client, agent_token)
    assert response.status_code == 201, response.text
    body = response.json()
    document_id = body["document"]["id"]
    assert body["document"]["status"] == "pending"
    assert body["version"]["version_number"] == 1
    assert body["version"]["status"] == "pending"
    assert "后台正在解析" in body["message"]

    listing = await client.get(
        "/api/v1/knowledge/documents", headers=_headers(test_token)
    )
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    item = listing.json()["items"][0]
    assert item["id"] == document_id
    assert item["chunk_count"] == 0

    detail = await client.get(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=_headers(test_token),
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["document"]["id"] == document_id
    assert len(payload["versions"]) == 1
    assert payload["chunks"] == []

    download = await client.get(
        f"/api/v1/knowledge/documents/{document_id}/download",
        headers=_headers(test_token),
    )
    assert download.status_code == 200
    assert download.content == POLICY_TEXT.encode("utf-8")
    assert "attachment" in download.headers["content-disposition"]


async def test_upload_requires_manage_permission(
    client, test_token, test_user, api_storage
):
    """只有 knowledge:read 的客户不能上传。"""

    response = await _upload(client, test_token)
    assert response.status_code == 403


async def test_upload_rejects_invalid_file(
    client, agent_token, api_storage
):
    """非法扩展名与空文件返回 400。"""

    bad_ext = await _upload(client, agent_token, filename="malware.exe")
    assert bad_ext.status_code == 400

    empty = await _upload(client, agent_token, filename="empty.txt", content="")
    assert empty.status_code == 400
    assert "为空" in empty.json()["detail"]


async def test_cross_tenant_document_is_hidden(
    client, agent_token, api_storage
):
    """另一个租户无法读取详情或下载，统一返回 404。"""

    created = await _upload(client, agent_token)
    document_id = created.json()["document"]["id"]
    other = await _create_tenant_user("other", ["knowledge:read"])

    detail = await client.get(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=_headers(other["token"]),
    )
    download = await client.get(
        f"/api/v1/knowledge/documents/{document_id}/download",
        headers=_headers(other["token"]),
    )
    versions = await client.post(
        f"/api/v1/knowledge/documents/{document_id}/versions",
        headers=_headers(other["token"]),
        files={"file": ("v2.txt", b"new content 123", "text/plain")},
    )
    assert detail.status_code == 404
    assert download.status_code == 404
    assert versions.status_code == 403  # 该租户没有 manage 权限


async def test_version_upload_retry_and_archive(
    client, agent_token, api_storage
):
    """新版本上传与归档状态流转。"""

    created = await _upload(client, agent_token)
    document_id = created.json()["document"]["id"]

    version_response = await client.post(
        f"/api/v1/knowledge/documents/{document_id}/versions",
        headers=_headers(agent_token),
        files={"file": ("policy-v2.txt", (POLICY_TEXT + "补充条款").encode(), "text/plain")},
    )
    assert version_response.status_code == 201, version_response.text
    assert version_response.json()["version"]["version_number"] == 2

    detail = await client.get(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=_headers(agent_token),
    )
    version_id = next(
        item["id"]
        for item in detail.json()["versions"]
        if item["version_number"] == 2
    )
    retry = await client.post(
        f"/api/v1/knowledge/documents/{document_id}/versions/{version_id}/retry",
        headers=_headers(agent_token),
    )
    # 版本尚未失败，不允许重试。
    assert retry.status_code == 409

    archived = await client.delete(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=_headers(agent_token),
    )
    assert archived.status_code == 204

    listing = await client.get(
        "/api/v1/knowledge/documents", headers=_headers(agent_token)
    )
    assert listing.json()["total"] == 0

    upload_after_archive = await client.post(
        f"/api/v1/knowledge/documents/{document_id}/versions",
        headers=_headers(agent_token),
        files={"file": ("v3.txt", b"content after archive", "text/plain")},
    )
    assert upload_after_archive.status_code == 404


async def test_unknown_document_returns_404(client, test_token):
    """不存在的文档统一返回 404。"""

    response = await client.get(
        f"/api/v1/knowledge/documents/{uuid.uuid4()}",
        headers=_headers(test_token),
    )
    assert response.status_code == 404
