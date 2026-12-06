"""第十三章：知识库 Tool 与 Agent 端到端测试。

使用真实 LangGraph + 真实 PostgreSQL，模型使用 FakeChatModel；
Embedding 使用确定性 Fake Provider，不伪装成真实 Ark 调用。
"""

import uuid

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import select

from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.config import settings
from app.knowledge.embedding import FakeEmbeddingProvider
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from app.models.run_event import RunEvent, RunEventType
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

KNOWLEDGE_TEXT = (
    "退款政策：商品签收后 7 天内支持无理由退货，退款在 3 个工作日内原路退回。"
)


def _provider() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)


async def _seed_document(tenant_id, user_id) -> tuple[Document, DocumentVersion, DocumentChunk]:
    """直接写入真实文档、版本与切片，供检索/引用测试使用。"""

    provider = _provider()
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
        return document, version, chunk


def _chat_model_final(answer: str) -> FakeChatModel:
    """构造「先检索、再回答」的模型输出。"""

    return FakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_after_sales_knowledge",
                        "args": {"query": KNOWLEDGE_TEXT, "top_k": 3},
                        "id": "call_knowledge_001",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content=answer),
        ]
    )


@pytest.fixture(autouse=True)
def fake_embedding(monkeypatch):
    """检索 Service 默认 Provider 替换为确定性 Fake。"""

    from app.services import knowledge_retrieval_service

    monkeypatch.setattr(
        knowledge_retrieval_service.embedding_module,
        "get_embedding_provider",
        lambda: _provider(),
    )


async def test_agent_uses_knowledge_tool_and_returns_citations(
    test_tenant, test_agent
):
    """Agent 通过真实 ToolNode 调用知识库，引用绑定真实 Chunk。"""

    _, _, chunk = await _seed_document(test_tenant["id"], test_agent["id"])
    graph = build_ticket_agent_graph(_chat_model_final("签收后 7 天内可以申请退货。"))

    async with TestSessionLocal() as db:
        context = TicketAgentContext(
            db=db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
        )
        result = await run_ticket_agent(graph, "退款政策是什么？", context)

    assert result["task_status"] == "completed"
    assert result["messages"][-1].content == "签收后 7 天内可以申请退货。"
    assert len(context.knowledge_citations) == 1
    citation = next(iter(context.knowledge_citations.values()))
    assert citation["chunk_id"] == str(chunk.id)
    assert citation["document_id"] == str(chunk.document_id)
    assert citation["document_title"] == "退款政策"
    assert citation["excerpt"]
    # 引用里不能出现租户等内部字段。
    assert "tenant_id" not in citation


async def test_run_records_knowledge_events_and_persists_citations(
    test_tenant, test_agent
):
    """后台 Run 写入 started/completed 事件，并把引用持久化到 Run。"""

    _, _, chunk = await _seed_document(test_tenant["id"], test_agent["id"])
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            message="退款政策是什么？",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        run_id = run.id

    graph = build_ticket_agent_graph(_chat_model_final("签收后 7 天内可以申请退货。"))
    async with TestSessionLocal() as db:
        context = TicketAgentContext(
            db=None,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            run_id=run_id,
            attempt=1,
            session_factory=TestSessionLocal,
        )
        await run_ticket_agent(
            graph,
            "退款政策是什么？",
            context,
            run_id=run_id,
            attempt=1,
            event_session_factory=TestSessionLocal,
        )

    async with TestSessionLocal() as db:
        events = list(
            await db.scalars(
                select(RunEvent)
                .where(
                    RunEvent.run_id == run_id,
                    RunEvent.event_type.in_(
                        [
                            RunEventType.KNOWLEDGE_SEARCH_STARTED,
                            RunEventType.KNOWLEDGE_SEARCH_COMPLETED,
                        ]
                    ),
                )
                .order_by(RunEvent.seq)
            )
        )
        run = await db.get(AgentRun, run_id)

    assert [event.event_type for event in events] == [
        RunEventType.KNOWLEDGE_SEARCH_STARTED,
        RunEventType.KNOWLEDGE_SEARCH_COMPLETED,
    ]
    assert events[0].knowledge_search_id == events[1].knowledge_search_id
    assert events[1].hit_count == 1
    assert events[1].knowledge_search_id is not None
    assert run.citations and run.citations[0]["chunk_id"] == str(chunk.id)


async def test_permission_denied_returns_safe_result_and_failed_event(
    test_tenant, test_agent
):
    """无权限用户检索时，不返回知识内容，只写入安全的失败事件。"""

    await _seed_document(test_tenant["id"], test_agent["id"])
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            message="退款政策是什么？",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        run_id = run.id

    graph = build_ticket_agent_graph(_chat_model_final("我无法访问知识库。"))
    async with TestSessionLocal() as db:
        context = TicketAgentContext(
            db=None,
            tenant_id=test_tenant["id"],
            # 不存在的用户没有任何角色/权限。
            user_id=uuid.uuid4(),
            run_id=run_id,
            attempt=1,
            session_factory=TestSessionLocal,
        )
        result = await run_ticket_agent(
            graph,
            "退款政策是什么？",
            context,
            run_id=run_id,
            attempt=1,
            event_session_factory=TestSessionLocal,
        )

    assert result["task_status"] == "completed"
    assert context.knowledge_citations == {}

    async with TestSessionLocal() as db:
        failed = await db.scalar(
            select(RunEvent).where(
                RunEvent.run_id == run_id,
                RunEvent.event_type == RunEventType.KNOWLEDGE_SEARCH_FAILED,
            )
        )
        run = await db.get(AgentRun, run_id)
    assert failed is not None
    assert failed.error
    assert "Traceback" not in failed.error
    assert run.citations in (None, [])


async def test_knowledge_tool_is_registered():
    """知识库工具必须注册进 ALL_TOOLS，模型才能看到。"""

    from app.agents.ticket_agent.tools import ALL_TOOLS

    assert "search_after_sales_knowledge" in {tool.name for tool in ALL_TOOLS}


def test_knowledge_tool_schema_only_exposes_query_and_top_k():
    """模型不能传 tenant_id / 权限过滤条件，租户身份只来自运行时上下文。"""

    from app.agents.ticket_agent.tools.knowledge_tools import SearchKnowledgeInput

    properties = SearchKnowledgeInput.model_json_schema()["properties"]
    assert set(properties) == {"query", "top_k"}
    assert "tenant_id" not in properties
