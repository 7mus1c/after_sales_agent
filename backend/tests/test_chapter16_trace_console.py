"""第十六章：执行轨迹控制台的真实端到端测试。

覆盖：Trace 总览、多 Attempt 历史、Tool 详情与快照脱敏、RAG 检索与引用
二次授权、审批关联、模型调用 Token 持久化与去重、耗时统计（含缺失结束
事件）、Checkpoint 授权只读查询、跨租户/越权访问、分页排序与迁移。

全部使用真实 PostgreSQL、真实 Graph 与真实 Worker 执行入口；
模型使用真实 BaseChatModel 子类（携带 usage_metadata），不 Mock Checkpointer。
"""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import delete, func, select, text

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.knowledge.embedding import FakeEmbeddingProvider
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from app.models.model_call import ModelCall, ModelCallStatus
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.run_event import RunEvent, RunEventType
from app.models.tenant import Tenant
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.models.user import User
from app.models.user_role import UserRole
from app.services import (
    agent_run_service,
    model_call_service,
    recovery_task_service,
    trace_service,
)
from app.services.trace_sanitizer import sanitize_text, sanitize_value
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
LEASE_OWNER = "chapter16-trace-worker"

KNOWLEDGE_TEXT = "退款政策：签收后 7 天内支持无理由退货，退款 3 个工作日原路退回。"


class UsageChatModel(BaseChatModel):
    """真实 BaseChatModel：发出 chat model 事件，并携带 Provider usage。"""

    responses: list[Any] = []
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "usage-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _next(self) -> Any:
        response = self.responses[self.index]
        self.index += 1
        if isinstance(response, Exception):
            raise response
        return response

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next())])

    async def _agenerate(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> ChatResult:
        return self._generate(messages, stop, run_manager, **kwargs)


def _usage_message(content: str = "已完成", tokens=(10, 4, 14)) -> AIMessage:
    input_tokens, output_tokens, total_tokens = tokens
    return AIMessage(
        content=content,
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        },
    )


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"id": call_id, "name": name, "args": args}],
    )


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


@pytest.fixture(autouse=True)
def fake_embedding(monkeypatch):
    """知识检索使用确定性 Fake Provider，不访问真实 Ark。"""

    from app.services import knowledge_retrieval_service

    monkeypatch.setattr(
        knowledge_retrieval_service.embedding_module,
        "get_embedding_provider",
        lambda: FakeEmbeddingProvider(
            dimension=settings.ARK_EMBEDDING_DIMENSION
        ),
    )


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _submit(client, token, message="查询我的工单") -> UUID:
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    return UUID(response.json()["run_id"])


async def _claim():
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 60)
    assert run is not None
    return run


async def _execute(model, run, checkpointer=None, timeout: int = 60) -> None:
    graph = build_ticket_agent_graph(model, checkpointer=checkpointer)
    await agent_runs.execute_run(graph, run, timeout)


async def _run_row(run_id) -> AgentRun:
    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
    assert run is not None
    return run


async def _trace(client, token, run_id, attempt=1, suffix="trace", **params):
    query = "&".join(f"{key}={value}" for key, value in params.items())
    url = f"{RUNS_URL}/{run_id}/attempts/{attempt}/{suffix}"
    if query:
        url = f"{url}?{query}"
    return await client.get(url, headers=_auth(token))


async def _overview(client, token, run_id):
    response = await client.get(
        f"{RUNS_URL}/{run_id}/trace", headers=_auth(token)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _seed_document(tenant_id, user_id):
    provider = FakeEmbeddingProvider(
        dimension=settings.ARK_EMBEDDING_DIMENSION
    )
    vector = await provider.embed_query(KNOWLEDGE_TEXT)
    storage_key = f"{tenant_id}/{uuid.uuid4().hex}.txt"
    async with TestSessionLocal() as db:
        document = Document(
            tenant_id=tenant_id,
            title="退款政策",
            filename="refund.txt",
            mime_type="text/plain",
            file_size=len(KNOWLEDGE_TEXT.encode()),
            storage_key=storage_key,
            category="policy",
            status=DocumentStatus.ACTIVE,
            created_by=user_id,
        )
        db.add(document)
        await db.flush()
        version = DocumentVersion(
            tenant_id=tenant_id,
            document_id=document.id,
            version_number=1,
            file_hash="a" * 64,
            storage_key=storage_key,
            status=DocumentVersionStatus.COMPLETED,
            chunk_count=1,
            embedding_model=settings.ARK_EMBEDDING_MODEL,
            embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
        )
        db.add(version)
        await db.flush()
        chunk = DocumentChunk(
            tenant_id=tenant_id,
            document_id=document.id,
            version_id=version.id,
            chunk_index=0,
            content=KNOWLEDGE_TEXT,
            content_hash="b" * 64,
            chunk_metadata={"source": "test"},
            page_number=1,
            section_title="退款政策",
            start_offset=0,
            end_offset=len(KNOWLEDGE_TEXT),
            embedding=vector,
            embedding_model=settings.ARK_EMBEDDING_MODEL,
            embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
        )
        db.add(chunk)
        document.active_version_id = version.id
        await db.commit()
    return document, chunk


async def _create_guest_user(test_tenant) -> dict:
    """同租户内没有任何权限的用户，用于验证 403。"""

    async with TestSessionLocal.begin() as db:
        role = Role(
            tenant_id=test_tenant["id"],
            name="访客",
            code=f"guest-{uuid.uuid4().hex[:8]}",
        )
        db.add(role)
        await db.flush()
        user = User(
            tenant_id=test_tenant["id"],
            username=f"guest_{uuid.uuid4().hex[:8]}",
            email=f"guest_{uuid.uuid4().hex[:8]}@example.com",
            password=hash_password("TestPassword123"),
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(
            UserRole(
                tenant_id=test_tenant["id"], user_id=user.id, role_id=role.id
            )
        )
        user_id, role_id = user.id, role.id

    return {
        "token": create_access_token(str(user_id), str(test_tenant["id"])),
        "user_id": user_id,
        "role_id": role_id,
    }


async def _drop_guest_user(test_tenant, guest) -> None:
    async with TestSessionLocal() as db:
        await db.execute(
            delete(UserRole).where(UserRole.user_id == guest["user_id"])
        )
        await db.execute(delete(User).where(User.id == guest["user_id"]))
        await db.execute(delete(Role).where(Role.id == guest["role_id"]))
        await db.commit()


async def _create_other_tenant_user() -> dict:
    """另一个租户中拥有 agent:trace 权限的用户，用于验证跨租户 404。"""

    async with TestSessionLocal.begin() as db:
        permission = await db.scalar(
            select(Permission).where(
                Permission.code == trace_service.TRACE_PERMISSION
            )
        )
        assert permission is not None
        tenant = Tenant(name="其他企业", code=f"pytest-other-{uuid.uuid4().hex[:10]}")
        db.add(tenant)
        await db.flush()
        role = Role(tenant_id=tenant.id, name="客服", code="agent")
        db.add(role)
        await db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        user = User(
            tenant_id=tenant.id,
            username=f"other_{uuid.uuid4().hex[:8]}",
            email=f"other_{uuid.uuid4().hex[:8]}@example.com",
            password=hash_password("TestPassword123"),
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        tenant_id, user_id, role_id = tenant.id, user.id, role.id

    return {
        "token": create_access_token(str(user_id), str(tenant_id)),
        "tenant_id": tenant_id,
        "user_id": user_id,
        "role_id": role_id,
    }


async def _drop_other_tenant(other) -> None:
    async with TestSessionLocal() as db:
        await db.execute(delete(UserRole).where(UserRole.user_id == other["user_id"]))
        await db.execute(delete(User).where(User.id == other["user_id"]))
        await db.execute(
            delete(RolePermission).where(RolePermission.role_id == other["role_id"])
        )
        await db.execute(delete(Role).where(Role.id == other["role_id"]))
        await db.execute(delete(Tenant).where(Tenant.id == other["tenant_id"]))
        await db.commit()


async def test_trace_overview_reports_run_tokens_and_durations(
    client, test_token
):
    """场景 A：Run 完成后的轨迹总览包含模型调用、Token 与真实耗时。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    await _execute(UsageChatModel(responses=[_usage_message()]), run)

    overview = await _overview(client, test_token, run_id)
    assert overview["run"]["run_id"] == str(run_id)
    assert overview["run"]["status"] == "completed"
    assert overview["run"]["thread_id"].endswith("-a1")
    assert overview["run"]["result_available"] is True

    assert len(overview["attempts"]) == 1
    attempt = overview["attempts"][0]
    assert attempt["attempt"] == 1
    assert attempt["status"] == "completed"
    assert attempt["retried"] is False
    assert attempt["duration"]["complete"] is True
    assert attempt["duration"]["duration_ms"] is not None

    totals = overview["totals"]
    assert totals["model_calls"] == 1
    assert totals["tokens"]["available"] is True
    assert totals["tokens"]["input_tokens"] == 10
    assert totals["tokens"]["output_tokens"] == 4
    assert totals["tokens"]["total_tokens"] == 14
    assert totals["model_duration"]["complete"] is True
    assert totals["run_duration"]["complete"] is True
    assert totals["citations"] == 0


async def test_attempt_history_keeps_failed_attempt_and_isolates_events(
    client, test_token
):
    """场景 C：失败重试后两次尝试分别可见，旧事件不会被新尝试覆盖。"""

    run_id = await _submit(client, test_token, "创建工单")
    run = await _claim()
    await _execute(UsageChatModel(responses=[RuntimeError("provider down")]), run)
    assert (await _run_row(run_id)).status == AgentRunStatus.FAILED

    retry = await client.post(
        f"{RUNS_URL}/{run_id}/retry",
        json={"attempt": 1},
        headers=_auth(test_token),
    )
    assert retry.status_code == 202, retry.text

    second = await _claim()
    assert second.attempt == 2
    await _execute(UsageChatModel(responses=[_usage_message("第二次成功")]), second)

    overview = await _overview(client, test_token, run_id)
    attempts = overview["attempts"]
    assert [item["attempt"] for item in attempts] == [1, 2]
    assert attempts[0]["status"] == "failed"
    assert attempts[0]["retried"] is True
    assert attempts[0]["superseded_by"] == 2
    assert attempts[0]["error"]
    assert attempts[1]["status"] == "completed"
    assert attempts[1]["retried"] is False

    first_events = await _trace(client, test_token, run_id, 1, "events")
    assert first_events.status_code == 200
    first_body = first_events.json()
    assert first_body["total"] >= 2
    assert {item["attempt"] for item in first_body["items"]} == {1}
    assert any(item["event_type"] == "status_changed" and item["status"] == "failed"
               for item in first_body["items"])

    second_events = await _trace(client, test_token, run_id, 2, "events")
    assert {item["attempt"] for item in second_events.json()["items"]} == {2}
    assert all(item["status"] != "failed" for item in second_events.json()["items"])

    # Attempt 越界与不存在：统一 404，不泄露其他 Attempt。
    assert (await _trace(client, test_token, run_id, 3, "events")).status_code == 404
    assert (await _trace(client, test_token, run_id, 0, "events")).status_code == 404


async def test_readonly_tool_details_have_no_fabricated_snapshot(
    client, test_token
):
    """只读工具没有 ToolExecution：详情明确标注快照不可用。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    model = UsageChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tc-missing",
                        "name": "get_ticket_tool",
                        "args": {"ticket_id": str(uuid.uuid4())},
                    },
                    {
                        "id": "tc-list",
                        "name": "list_tickets_tool",
                        "args": {},
                    },
                ],
            ),
            _usage_message(),
        ]
    )
    await _execute(model, run)

    response = await _trace(client, test_token, run_id, 1, "tools")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    by_name = {item["tool_name"]: item for item in body["items"]}
    assert set(by_name) == {"get_ticket_tool", "list_tickets_tool"}
    for item in body["items"]:
        assert item["snapshot_available"] is False
        assert item["input_summary"] is None
        assert item["output_summary"] is None
        assert item["tool_call_id"] is None
        assert item["duration"]["complete"] is True
    assert by_name["get_ticket_tool"]["status"] == "business_failed"
    assert by_name["get_ticket_tool"]["business_success"] is False
    assert by_name["list_tickets_tool"]["status"] == "succeeded"
    assert by_name["list_tickets_tool"]["business_success"] is True


async def test_approval_and_side_effect_tool_snapshot_link_to_timeline(
    client, test_token, test_agent, agent_token, postgres_checkpointer
):
    """场景 B：审批暂停 → 批准 → Worker 恢复，Tool 快照与审批详情可追溯。"""

    run_id = await _submit(client, test_token, "创建工单")
    run = await _claim()
    await _execute(
        FakeChatModel(
            [
                _tool_call(
                    "create_ticket_tool",
                    {
                        "title": "打印机故障",
                        "description": "无法打印",
                        "priority": "high",
                    },
                    "tc-trace-create",
                )
            ]
        ),
        run,
        checkpointer=postgres_checkpointer,
    )

    paused = await _run_row(run_id)
    assert paused.status == AgentRunStatus.WAITING_APPROVAL

    from app.models.approval import Approval

    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(Approval.run_id == run_id)
        )
    assert approval is not None and approval.status == ApprovalStatus.PENDING

    # 审批等待时 Run 状态仍以 AgentRun 为准，不能因为审批存在就显示完成。
    overview = await _overview(client, test_token, run_id)
    assert overview["run"]["status"] == "waiting_approval"
    assert overview["attempts"][0]["has_approval_wait"] is True

    decision = await client.post(
        f"/api/v1/agent/approvals/{approval.id}/approve",
        headers=_auth(agent_token),
    )
    assert decision.status_code == 200, decision.text
    assert decision.json()["status"] == "approved"

    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    graph = build_ticket_agent_graph(
        FakeChatModel([_usage_message("工单已创建")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(graph, task, 60)
    assert (await _run_row(run_id)).status == AgentRunStatus.COMPLETED

    approvals = await _trace(client, test_token, run_id, 1, "approvals")
    assert approvals.status_code == 200, approvals.text
    approval_items = approvals.json()
    assert len(approval_items) == 1
    assert approval_items[0]["approval_id"] == str(approval.id)
    assert approval_items[0]["status"] == "approved"
    assert approval_items[0]["decided_by"] == str(test_agent["id"])
    assert approval_items[0]["tool_call_id"] == "tc-trace-create"
    assert approval_items[0]["payload_summary"]["tool_name"] == (
        "create_ticket_tool"
    )
    # 不返回原始审批参数快照字段名，避免整包 JSONB 透传。
    assert "payload_snapshot" not in approval_items[0]

    tools = await _trace(client, test_token, run_id, 1, "tools")
    assert tools.status_code == 200
    tool_items = tools.json()["items"]
    # 审批暂停时原 Tool Runnable 只有开始事件；恢复后新的 Runnable 完成执行。
    # 轨迹保留两段真实过程，但不伪造暂停段的快照与耗时。
    completed = [
        item for item in tool_items if item["snapshot_available"] is True
    ]
    assert len(completed) == 1
    detail = completed[0]
    assert detail["tool_call_id"] == "tc-trace-create"
    assert detail["tool_id"] is not None
    assert detail["status"] == "succeeded"
    assert detail["business_success"] is True
    assert detail["input_summary"]["title"] == "打印机故障"
    assert detail["output_summary"]["success"] is True
    assert detail["redacted_fields"] == 0
    assert detail["truncated"] is False

    interrupted = [
        item for item in tool_items if item["snapshot_available"] is False
    ]
    assert len(interrupted) == 1
    assert interrupted[0]["status"] == "running"
    assert interrupted[0]["duration"]["complete"] is False
    assert interrupted[0]["duration"]["duration_ms"] is None


def test_sanitizer_redacts_sensitive_fields_and_truncates():
    """脱敏：敏感字段名、未知字段与超长文本都按白名单策略处理。"""

    payload = {
        "title": "正常标题",
        "api_key": "sk-secret",
        "description": "x" * 500,
        "internal": {"password": "p@ss"},
    }
    result = sanitize_value(payload)
    assert result.preview["title"] == "正常标题"
    assert result.preview["api_key"] == "***"
    assert "internal" not in result.preview
    assert result.hidden_fields == 1
    assert result.redacted_fields == 1
    assert result.truncated is True
    assert result.preview["description"].endswith("…")


def test_sanitizer_unknown_fields_are_hidden():
    """未知字段默认隐藏，不进入摘要也不泄露字段内容。"""

    result = sanitize_value({
        "title": "打印机故障",
        "internal_debug_blob": "secret-token-value",
        "customer_profile": {"nickname": "不应展示"},
    })
    assert result.preview == {"title": "打印机故障"}
    assert result.hidden_fields == 2
    assert "secret-token-value" not in str(result.preview)
    assert "customer_profile" not in str(result.preview)


def test_sanitizer_masks_common_personal_information():
    """手机号、邮箱、身份证号、银行卡号与地址在自由文本中都被脱敏。"""

    text = (
        "联系 13812345678 或 user@example.com，身份证 11010119900101123X，"
        "卡号 6222020200112233445，收货地址：北京市朝阳区测试路 1 号"
    )
    result = sanitize_value({"description": text})
    preview = result.preview["description"]
    for raw in (
        "13812345678",
        "user@example.com",
        "11010119900101123X",
        "6222020200112233445",
        "北京市朝阳区测试路 1 号",
    ):
        assert raw not in preview
    assert "***@***" in preview
    assert result.redacted_fields >= 4


def test_sanitizer_masks_phone_next_to_chinese():
    """中文紧邻手机号也能脱敏：中文与数字之间没有单词边界，不能依赖边界断言。"""

    result = sanitize_text("联系电话13812345678")
    assert result.preview == "联系电话1**********"
    assert "13812345678" not in result.preview
    assert result.redacted_fields == 1


def test_sanitizer_masks_id_card_next_to_chinese():
    """中文紧邻身份证号也能脱敏，末位 X 同样被遮住。"""

    result = sanitize_text("身份证号11010119900101123X")
    assert result.preview == "身份证号******"
    assert "11010119900101123X" not in result.preview
    assert result.redacted_fields == 1


def test_sanitizer_masks_bank_card_next_to_chinese():
    """中文紧邻银行卡号也能脱敏。"""

    result = sanitize_text("银行卡号6222020200112233445")
    assert result.preview == "银行卡号****"
    assert "6222020200112233445" not in result.preview
    assert result.redacted_fields == 1


def test_sanitizer_masks_pii_surrounded_by_space_and_punctuation():
    """空格、括号、标点包围的个人信息同样被脱敏。"""

    text = "手机 13812345678，备用(13900001111)；卡号[6222020200112233445]。"
    result = sanitize_text(text)
    for raw in ("13812345678", "13900001111", "6222020200112233445"):
        assert raw not in result.preview
    assert result.preview.count("1**********") == 2
    assert result.redacted_fields == 3


def test_sanitizer_does_not_cut_pii_out_of_longer_digits():
    """更长数字串里的片段不能被截取局部脱敏，避免破坏业务编号。"""

    text = "订单号 1381234567890，流水 62220202001122334455"
    result = sanitize_text(text)
    assert result.preview == text
    assert result.redacted_fields == 0


def test_sanitizer_keeps_plain_error_text_readable():
    """普通错误文本不做任何变形，仍保持可读。"""

    text = "模型调用超时，请稍后重试（第 2 次尝试）。"
    result = sanitize_text(text)
    assert result.preview == text
    assert result.redacted_fields == 0
    assert result.truncated is False


def test_sanitizer_nested_object_and_array_follow_whitelist():
    """嵌套对象与数组同样逐字段走白名单，未知字段不泄露。"""

    result = sanitize_value({
        "ticket": {
            "title": "工单",
            "description": "描述",
            "phone": "13812345678",
            "internal_note": "内部备注",
        },
        "items": [
            {"sku": "SKU-1", "name": "商品", "secret_note": "不应展示"},
            {"sku": "SKU-2"},
        ],
    })
    ticket = result.preview["ticket"]
    assert ticket["title"] == "工单"
    assert ticket["phone"] == "***"
    assert "internal_note" not in ticket
    assert result.preview["items"][0]["sku"] == "SKU-1"
    # 敏感字段名优先于白名单：保留键名但值被替换为掩码。
    assert result.preview["items"][0]["secret_note"] == "***"
    assert result.redacted_fields == 2
    assert result.hidden_fields == 1


def test_sanitizer_free_text_never_returns_full_business_text():
    """自由文本有长度上限，不把完整业务文本无条件返回。"""

    long_text = "退款原因说明" * 100
    result = sanitize_value({"description": long_text})
    preview = result.preview["description"]
    assert result.truncated is True
    assert preview.endswith("…")
    assert len(preview) <= 161
    assert long_text not in preview


def test_sanitizer_cannot_bypass_via_nested_fields():
    """敏感值不能通过改名或嵌套结构绕过白名单。"""

    result = sanitize_value({
        "arguments": {
            "order_id": "order-1",
            "meta": {"password": "p@ss", "email": "a@b.com"},
        },
        "payload": {
            "token": "raw-token",
            "user_profile": {"id_card": "110101199001011234"},
        },
    })
    text = str(result.preview)
    assert "p@ss" not in text
    assert "a@b.com" not in text
    assert "raw-token" not in text
    assert "110101199001011234" not in text
    assert result.preview["arguments"]["order_id"] == "order-1"


def test_sanitizer_keeps_legitimate_summary():
    """合法的工具输出摘要仍能正常展示。"""

    result = sanitize_value({
        "success": True,
        "ticket": {
            "id": "ticket-1",
            "title": "打印机故障",
            "status": "open",
            "priority": "high",
        },
    })
    assert result.preview == {
        "success": True,
        "ticket": {
            "id": "ticket-1",
            "title": "打印机故障",
            "status": "open",
            "priority": "high",
        },
    }
    assert result.redacted_fields == 0
    assert result.hidden_fields == 0
    assert result.truncated is False


def _fake_execution(
    status: str, output: dict | None
) -> ToolExecution:
    """构造未落库的 ToolExecution，用于状态降级判断的单元测试。"""

    return ToolExecution(
        tool_call_id="tc-status",
        tool_name="create_ticket_tool",
        status=status,
        input_snapshot={},
        output_snapshot=output,
        attempt=1,
    )


def _fake_tool_end_event(event_type: RunEventType, success: bool | None):
    return RunEvent(
        seq=2,
        event_type=event_type,
        success=success,
        attempt=1,
        tool_id=uuid.uuid4(),
        tool_name="create_ticket_tool",
    )


@pytest.mark.parametrize(
    ("execution_status", "output", "expected"),
    [
        (ToolExecutionStatus.SUCCEEDED, {"success": True}, ("succeeded", True)),
        (
            ToolExecutionStatus.SUCCEEDED,
            {"success": False},
            ("business_failed", False),
        ),
        (
            ToolExecutionStatus.SUCCEEDED,
            {"success": "yes"},
            ("unknown_result", None),
        ),
        (ToolExecutionStatus.SUCCEEDED, None, ("unknown_result", None)),
        (ToolExecutionStatus.FAILED, {"success": True}, ("failed", None)),
        (ToolExecutionStatus.RUNNING, {}, ("running", None)),
    ],
)
def test_tool_status_degrades_from_execution(
    execution_status, output, expected
):
    """缺少终态事件时，按 ToolExecution + output.success 降级判断。"""

    execution = _fake_execution(execution_status, output)
    assert trace_service._tool_status(execution, None) == expected
    # 完全没有执行记录也没有终态事件：只能视为执行中。
    assert trace_service._tool_status(None, None) == ("running", None)


def test_tool_status_prefers_terminal_event():
    """RunEvent 终态事件优先，忽略与之冲突的 ToolExecution 状态。"""

    execution = _fake_execution(
        ToolExecutionStatus.SUCCEEDED, {"success": False}
    )

    completed = _fake_tool_end_event(RunEventType.TOOL_COMPLETED, True)
    assert trace_service._tool_status(execution, completed) == (
        "succeeded",
        True,
    )

    unknown = _fake_tool_end_event(RunEventType.TOOL_COMPLETED, None)
    assert trace_service._tool_status(execution, unknown) == (
        "unknown_result",
        None,
    )

    failed = _fake_tool_end_event(RunEventType.TOOL_FAILED, None)
    assert trace_service._tool_status(execution, failed) == ("failed", None)


def _fake_approval(**overrides) -> Approval:
    """构造未落库的审批单，用于审批自由文本脱敏的单元测试。"""

    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    values = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "run_id": uuid.uuid4(),
        "attempt": 1,
        "tool_call_id": "tc-approval",
        "tool_name": "create_refund_tool",
        "business_type": None,
        "business_id": None,
        "status": ApprovalStatus.PENDING,
        "approval_type": "tool_call",
        "title": "高风险工具待审批：create_refund_tool",
        "description": None,
        "payload_snapshot": {
            "tool_name": "create_refund_tool",
            "arguments": {"order_id": "order-1", "amount": 99},
            "business_snapshot": {"refund_id": "refund-1", "amount": 99},
        },
        "requested_by": uuid.uuid4(),
        "decided_by": None,
        "decision": None,
        "rejection_reason": None,
        "expires_at": now + timedelta(minutes=30),
        "decided_at": None,
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    return Approval(**values)


def test_approval_detail_sanitizes_free_text():
    """审批标题/描述/拒绝原因中的个人信息被脱敏，状态与业务数据不变。"""

    description = (
        "申请人电话 13812345678，邮箱 user@example.com，"
        "身份证 11010119900101123X，请尽快处理。"
    )
    rejection_reason = "资料不全，请联系 13900001111 补充。"
    decided_at = _now()
    approval = _fake_approval(
        status=ApprovalStatus.REJECTED,
        decision="rejected",
        description=description,
        rejection_reason=rejection_reason,
        decided_at=decided_at,
    )

    detail = trace_service._approval_detail(approval)

    assert "13812345678" not in detail.description
    assert "user@example.com" not in detail.description
    assert "11010119900101123X" not in detail.description
    assert "13900001111" not in detail.rejection_reason
    assert "***@***" in detail.description
    assert detail.redacted_fields >= 3
    # 审批状态、决定与原始快照都保持原样，只影响展示。
    assert detail.status == ApprovalStatus.REJECTED
    assert detail.decision == "rejected"
    assert detail.decided_at == decided_at
    assert approval.description == description
    assert approval.rejection_reason == rejection_reason


def test_approval_detail_truncates_long_free_text():
    """超长审批文本被截断并标记，不把完整业务文本透传给前端。"""

    long_description = "退款原因说明" * 500
    approval = _fake_approval(
        description=long_description,
        title="高风险工具待审批：" + "很长的标题" * 100,
    )

    detail = trace_service._approval_detail(approval)

    assert detail.truncated is True
    assert len(detail.description) <= 161
    assert detail.description.endswith("…")
    assert long_description not in detail.description
    assert len(detail.title) <= 121


def test_approval_detail_keeps_normal_text():
    """普通审批文本正常展示，不被误判为敏感或截断。"""

    approval = _fake_approval(
        description="工具 create_refund_tool 请求执行，参数快照已记录。",
    )

    detail = trace_service._approval_detail(approval)

    assert detail.title == "高风险工具待审批：create_refund_tool"
    assert detail.description == (
        "工具 create_refund_tool 请求执行，参数快照已记录。"
    )
    assert detail.rejection_reason is None
    assert detail.redacted_fields == 0
    assert detail.hidden_fields == 0
    assert detail.truncated is False
    assert detail.payload_summary["tool_name"] == "create_refund_tool"
    assert detail.payload_summary["arguments"]["order_id"] == "order-1"


def _fake_run(**overrides) -> AgentRun:
    """构造未落库的 Run，用于 Run 级自由文本脱敏的单元测试。"""

    values = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "message": "查询我的工单",
        "status": AgentRunStatus.FAILED,
        "attempt": 1,
        "execution_token": 1,
        "thread_id": f"run-{uuid.uuid4().hex}",
        "ticket_id": None,
        "result": None,
        "citations": None,
        "error": None,
        "created_at": datetime.now(UTC),
        "started_at": None,
        "finished_at": None,
        "deadline_at": None,
    }
    values.update(overrides)
    return AgentRun(**values)


def test_run_info_sanitizes_message_and_error():
    """Run 的用户消息与失败原因在展示前脱敏，ORM 原始值不被修改。"""

    message = "我的手机号13812345678，邮箱 user@example.com，帮我查工单"
    error = "下游校验失败：身份证号11010119900101123X 不合法"
    run = _fake_run(message=message, error=error)

    info = trace_service.run_info(run)

    assert "13812345678" not in info.message
    assert "user@example.com" not in info.message
    assert "***@***" in info.message
    assert "11010119900101123X" not in info.error
    assert info.error.startswith("下游校验失败")
    # 脱敏只作用于展示层：原始 ORM 对象保持原样。
    assert run.message == message
    assert run.error == error


def test_run_info_keeps_empty_error_semantics():
    """允许为空的 error 保持 None，普通消息不被误伤。"""

    info = trace_service.run_info(_fake_run(message="查询我的工单", error=None))

    assert info.error is None
    assert info.message == "查询我的工单"


def test_attempt_summary_sanitizes_error():
    """Attempt 失败原因脱敏后展示，状态事件对象本身不被改写。"""

    error = "工具执行异常：联系人 13900001111，卡号 6222020200112233445"
    event = RunEvent(
        seq=3,
        event_type=RunEventType.STATUS_CHANGED,
        status=AgentRunStatus.FAILED,
        attempt=1,
        error=error,
        created_at=datetime.now(UTC),
    )

    summary = trace_service._build_attempt(
        1,
        stats=None,
        status_events=[event],
        calls=[],
        approvals=[],
        step_pairs=[],
        tool_pairs=[],
        tool_ids=set(),
        knowledge_pairs=[],
        knowledge_count=0,
        next_attempt=None,
    )

    assert summary.status == AgentRunStatus.FAILED
    assert "13900001111" not in summary.error
    assert "6222020200112233445" not in summary.error
    assert summary.error.startswith("工具执行异常")
    assert event.error == error


def _now():
    from datetime import UTC, datetime

    return datetime.now(UTC)


async def test_model_call_tokens_unavailable_and_duplicate_dedup(
    client, test_token
):
    """Provider 未返回 usage 时标记 unavailable；重复事件只写一条记录。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    # 不带 usage_metadata 的模型响应。
    await _execute(UsageChatModel(responses=[AIMessage(content="没有用量")]), run)

    response = await _trace(client, test_token, run_id, 1, "model-calls")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["status"] == "succeeded"
    assert body["items"][0]["tokens"]["available"] is False
    assert body["items"][0]["tokens"]["input_tokens"] is None
    assert body["tokens"]["available"] is False
    assert body["tokens"]["calls_without_usage"] == 1

    # 重复投递同一模型调用事件：唯一约束保证只写一条。
    # 使用一条仍在执行中的 Run，确保统计写入通过 execution_token 校验。
    dedup_run_id = await _submit(client, test_token)
    claimed = await _claim()
    async with TestSessionLocal.begin() as db:
        for _ in range(2):
            await model_call_service.record_started(
                db,
                dedup_run_id,
                claimed.attempt,
                tenant_id=claimed.tenant_id,
                call_id="duplicate-call",
                model_name="duplicate",
                node_name="agent",
                execution_token=claimed.execution_token,
            )
            await model_call_service.record_finished(
                db,
                dedup_run_id,
                claimed.attempt,
                tenant_id=claimed.tenant_id,
                call_id="duplicate-call",
                status=ModelCallStatus.SUCCEEDED,
                tokens=(7, 3, 10),
                error_type=None,
                execution_token=claimed.execution_token,
            )

    async with TestSessionLocal() as db:
        rows = (
            await db.scalars(
                select(ModelCall).where(ModelCall.run_id == dedup_run_id)
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].total_tokens == 10

    # 清理仍在执行中的 Run，避免影响其他测试的接管扫描。
    async with TestSessionLocal.begin() as db:
        await agent_run_service.cancel_run(
            db, claimed.tenant_id, claimed.user_id, dedup_run_id
        )


async def test_model_call_without_start_is_incomplete(client, test_token):
    """只观察到结束事件时 started_at 为空，耗时为 incomplete。"""

    run_id = await _submit(client, test_token)
    claimed = await _claim()
    async with TestSessionLocal.begin() as db:
        await model_call_service.record_finished(
            db,
            run_id,
            claimed.attempt,
            tenant_id=claimed.tenant_id,
            call_id="late-finish-without-start",
            status=ModelCallStatus.SUCCEEDED,
            tokens=(1, 1, 2),
            error_type=None,
            execution_token=claimed.execution_token,
        )

    body = (
        await _trace(client, test_token, run_id, 1, "model-calls")
    ).json()
    late = next(
        item
        for item in body["items"]
        if item["call_id"] == "late-finish-without-start"
    )
    assert late["started_at"] is None
    assert late["finished_at"] is not None
    assert late["duration"]["complete"] is False
    assert late["duration"]["duration_ms"] is None
    assert body["duration"]["incomplete_count"] == 1
    assert body["duration"]["complete"] is False

    async with TestSessionLocal.begin() as db:
        await agent_run_service.cancel_run(
            db, claimed.tenant_id, claimed.user_id, run_id
        )


async def test_knowledge_trace_citations_reauthorized(
    client, test_token, test_tenant, test_user
):
    """RAG：检索事件、耗时与引用来自真实检索；撤销权限后引用不再可读。"""

    document, chunk = await _seed_document(test_tenant["id"], test_user["id"])

    run_id = await _submit(client, test_token, "退款政策是什么？")
    run = await _claim()
    model = UsageChatModel(
        responses=[
            _tool_call(
                "search_after_sales_knowledge",
                {"query": KNOWLEDGE_TEXT, "top_k": 3},
                "tc-knowledge",
            ),
            _usage_message("签收后 7 天内可以退货。"),
        ]
    )
    await _execute(model, run)

    response = await _trace(client, test_token, run_id, 1, "knowledge-searches")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["searches"]) == 1
    search = body["searches"][0]
    assert search["status"] == "completed"
    assert search["hit_count"] == 1
    assert search["duration"]["complete"] is True
    assert search["duration"]["duration_ms"] is not None
    assert search["error"] is None

    assert len(body["citations"]) == 1
    citation = body["citations"][0]
    assert citation["accessible"] is True
    assert citation["attempt"] == 1
    assert citation["chunk_id"] == str(chunk.id)
    assert citation["document_id"] == str(document.id)
    assert citation["document_title"] == "退款政策"
    assert citation["page_number"] == 1
    assert citation["section_title"] == "退款政策"
    assert citation["excerpt"]
    # 不返回向量或完整检索上下文。
    assert "embedding" not in citation
    assert "content" not in citation

    # 撤销客户的 knowledge:read 权限后，历史引用必须按当前授权重新判定。
    async with TestSessionLocal() as db:
        permission = await db.scalar(
            select(Permission).where(Permission.code == "knowledge:read")
        )
        role_permission = await db.scalar(
            select(RolePermission).where(
                RolePermission.role_id == test_tenant["customer_role_id"],
                RolePermission.permission_id == permission.id,
            )
        )
        assert role_permission is not None
        await db.delete(role_permission)
        await db.commit()

    revoked = (
        await _trace(client, test_token, run_id, 1, "knowledge-searches")
    ).json()["citations"][0]
    assert revoked["accessible"] is False
    assert revoked["excerpt"] is None
    assert revoked["document_title"] is None
    assert revoked["chunk_id"] is None


async def test_knowledge_search_error_is_sanitized(client, test_token):
    """Knowledge Search 失败原因脱敏后返回，RunEvent 原始值不被修改。"""

    run_id = await _submit(client, test_token, "帮我查一下退款政策")
    await _claim()
    search_id = uuid.uuid4()
    error = "检索服务异常：用户电话13812345678，身份证11010119900101123X"

    async with TestSessionLocal.begin() as db:
        last_seq = await db.scalar(
            select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
        )
        base_seq = last_seq or 0
        db.add(
            RunEvent(
                run_id=run_id,
                seq=base_seq + 1,
                event_type=RunEventType.KNOWLEDGE_SEARCH_STARTED,
                attempt=1,
                knowledge_search_id=search_id,
            )
        )
        db.add(
            RunEvent(
                run_id=run_id,
                seq=base_seq + 2,
                event_type=RunEventType.KNOWLEDGE_SEARCH_FAILED,
                attempt=1,
                knowledge_search_id=search_id,
                error=error,
            )
        )

    response = await _trace(client, test_token, run_id, 1, "knowledge-searches")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["searches"]) == 1
    search = body["searches"][0]
    assert search["status"] == "failed"
    assert "13812345678" not in search["error"]
    assert "11010119900101123X" not in search["error"]
    assert search["error"].startswith("检索服务异常")

    # 原始事件仍保留未脱敏文本：脱敏只发生在展示层。
    async with TestSessionLocal() as db:
        stored = await db.scalar(
            select(RunEvent).where(
                RunEvent.run_id == run_id,
                RunEvent.event_type == RunEventType.KNOWLEDGE_SEARCH_FAILED,
            )
        )
    assert stored is not None
    assert stored.error == error
    assert (await _run_row(run_id)).message == "帮我查一下退款政策"


async def test_checkpoint_trace_is_readonly_and_permission_guarded(
    client, agent_token, postgres_checkpointer
):
    """Checkpoint：只读列表与安全状态摘要；普通查看权限不能读原始状态。"""

    run_id = await _submit(client, agent_token, "查询我的工单")
    run = await _claim()
    await _execute(
        UsageChatModel(responses=[_usage_message()]),
        run,
        checkpointer=postgres_checkpointer,
    )

    listing = await _trace(client, agent_token, run_id, 1, "checkpoints")
    assert listing.status_code == 200, listing.text
    page = listing.json()
    assert page["total"] >= 2
    assert page["items"][0]["thread_id"].endswith("-a1")
    assert page["items"][0]["source"] is not None
    assert page["items"][0]["step"] is not None
    # 倒序：子 Checkpoint 在前，且存在父子关系。
    newest = page["items"][0]
    assert newest["parent_checkpoint_id"] is not None

    detail = await client.get(
        f"{RUNS_URL}/{run_id}/attempts/1/checkpoints/{newest['checkpoint_id']}",
        headers=_auth(agent_token),
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["checkpoint_id"] == newest["checkpoint_id"]
    assert body["has_messages"] is True
    assert "messages" in body["channel_names"]
    # 状态摘要只允许白名单字段，绝不返回原始 messages / Prompt。
    assert set(body["state"]) <= {"task_status", "intent", "ticket_id"}
    assert "messages" not in body["state"]
    assert "SYSTEM_PROMPT" not in detail.text

    # 猜测其他线程的 Checkpoint ID 也不能跨线程读取。
    missing = await client.get(
        f"{RUNS_URL}/{run_id}/attempts/1/checkpoints/not-a-real-checkpoint",
        headers=_auth(agent_token),
    )
    assert missing.status_code == 404


async def test_checkpoint_requires_dedicated_permission(
    client, test_token, agent_token, postgres_checkpointer
):
    """普通 Run 查看权限不等于 Checkpoint 原始状态查看权限。"""

    run_id = await _submit(client, agent_token)
    run = await _claim()
    await _execute(
        UsageChatModel(responses=[_usage_message()]),
        run,
        checkpointer=postgres_checkpointer,
    )

    # 客户只有 agent:trace，没有 agent:trace:checkpoint，且也不是发起人。
    forbidden = await _trace(client, test_token, run_id, 1, "checkpoints")
    assert forbidden.status_code == 403


async def test_trace_rejects_cross_tenant_and_foreign_runs(
    client, test_token, agent_token, test_tenant
):
    """跨租户与同租户非发起人访问：统一 404；无权限用户 403。"""

    run_id = await _submit(client, test_token)

    # 同租户其他用户（有 agent:trace 权限但不是发起人）。
    foreign = await client.get(
        f"{RUNS_URL}/{run_id}/trace", headers=_auth(agent_token)
    )
    assert foreign.status_code == 404

    other = await _create_other_tenant_user()
    try:
        cross = await client.get(
            f"{RUNS_URL}/{run_id}/trace", headers=_auth(other["token"])
        )
        assert cross.status_code == 404
        cross_tools = await _trace(client, other["token"], run_id, 1, "tools")
        assert cross_tools.status_code == 404
    finally:
        await _drop_other_tenant(other)

    guest = await _create_guest_user(test_tenant)
    try:
        denied = await client.get(
            f"{RUNS_URL}/{run_id}/trace", headers=_auth(guest["token"])
        )
        assert denied.status_code == 403
    finally:
        await _drop_guest_user(test_tenant, guest)

    missing = await client.get(
        f"{RUNS_URL}/{uuid.uuid4()}/trace", headers=_auth(test_token)
    )
    assert missing.status_code == 404


async def test_trace_pagination_is_stable(client, test_token):
    """分页与稳定排序：逐页取完不重复、不遗漏。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    model = UsageChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tc-a",
                        "name": "list_tickets_tool",
                        "args": {},
                    },
                    {
                        "id": "tc-b",
                        "name": "list_tickets_tool",
                        "args": {},
                    },
                ],
            ),
            _usage_message(),
        ]
    )
    await _execute(model, run)

    first = (
        await _trace(client, test_token, run_id, 1, "tools", page=1, page_size=1)
    ).json()
    second = (
        await _trace(client, test_token, run_id, 1, "tools", page=2, page_size=1)
    ).json()
    third = (
        await _trace(client, test_token, run_id, 1, "tools", page=3, page_size=1)
    ).json()
    assert first["total"] == second["total"] == 2
    assert len(first["items"]) == len(second["items"]) == 1
    assert third["items"] == []
    assert first["items"][0]["tool_id"] != second["items"][0]["tool_id"]

    events = (
        await _trace(client, test_token, run_id, 1, "events", page=1, page_size=3)
    ).json()
    events_second = (
        await _trace(client, test_token, run_id, 1, "events", page=2, page_size=3)
    ).json()
    seqs = [item["seq"] for item in events["items"]]
    assert seqs == sorted(seqs)
    assert set(seqs).isdisjoint(
        {item["seq"] for item in events_second["items"]}
    )


async def test_trace_records_crash_recovery_attempt(client, test_token):
    """场景 D：崩溃接管在轨迹中标记 recovered，并保留失败原因。"""

    from datetime import timedelta

    from sqlalchemy import func, update

    run_id = await _submit(client, test_token)
    await _claim()
    # 模拟 Worker 崩溃：直接让超时扫描接管执行权。
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(
                deadline_at=func.clock_timestamp() - timedelta(seconds=1)
            )
        )
    async with TestSessionLocal.begin() as db:
        await agent_run_service.expire_runs(db)

    assert (await _run_row(run_id)).status == AgentRunStatus.RECOVERING

    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    graph = build_ticket_agent_graph(
        UsageChatModel(responses=[_usage_message()])
    )
    await agent_runs.recover_task(graph, task, 30)

    # 没有可用 Checkpoint：拒绝从头执行，Run 失败但恢复历史可追溯。
    overview = await _overview(client, test_token, run_id)
    attempt = overview["attempts"][0]
    assert attempt["recovered"] is True
    assert attempt["status"] == "failed"
    assert attempt["error"]
    assert (await _run_row(run_id)).status == AgentRunStatus.FAILED

    events = (
        await _trace(client, test_token, run_id, 1, "events")
    ).json()["items"]
    statuses = [item["status"] for item in events if item["status"]]
    assert "recovering" in statuses
    assert statuses[-1] == "failed"


async def test_migration_single_head_and_new_schema():
    """迁移：单一 head，model_calls 表与 tool_executions.tool_id 已生效。"""

    # 以迁移脚本的真实 head 为准。写死具体版本号会在后续新增迁移后误报，
    # 且无法区分「测试库落后」与「测试库超前」两种真实问题。
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移存在多个 head: {heads}"

    async with TestSessionLocal() as db:
        versions = (
            await db.execute(text("SELECT version_num FROM alembic_version"))
        ).scalars().all()
        assert versions == heads

        columns = (
            await db.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'model_calls'"
                )
            )
        ).scalars().all()
        assert {
            "run_id",
            "attempt",
            "call_id",
            "input_tokens",
            "output_tokens",
            "total_tokens",
        } <= set(columns)

        tool_columns = (
            await db.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'tool_executions'"
                )
            )
        ).scalars().all()
        assert "tool_id" in tool_columns

        indexes = (
            await db.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE tablename = 'model_calls'"
                )
            )
        ).scalars().all()
        assert "uq_model_calls_run_attempt_call" in indexes or any(
            "uq_model_calls_run_attempt_call" in name for name in indexes
        )
