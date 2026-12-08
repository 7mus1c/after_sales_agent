"""知识库检索工具。

模型只能传入 query 与 top_k，tenant_id / user_id 完全来自可信运行时上下文。
检索、权限过滤、引用复核全部由 Retrieval Service 在数据库边界完成；
工具本身不拼接向量 SQL，也不接受任何权限过滤表达式。
"""

import logging
import uuid

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.tools.ticket_tools import (
    _permission_denied,
    _tool_session,
)
from app.models.run_event import RunEventType
from app.services import (
    agent_run_service,
    knowledge_retrieval_service,
    run_event_service,
)

logger = logging.getLogger(__name__)

# 检索失败时返回给模型的安全文案：不包含异常、SQL 或 Provider 细节。
KNOWLEDGE_UNAVAILABLE = "知识库暂时不可用，请稍后重试。"
NO_EVIDENCE_MESSAGE = "知识库中没有找到足够相关的依据。"


class SearchKnowledgeInput(BaseModel):
    """模型可见参数：只允许问题与 Top-K。"""

    query: str = Field(
        min_length=1,
        max_length=1000,
        description="用户关于售后政策、退款/退货/换货规则等问题",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=10,
        description="希望返回的知识片段数量，1-10",
    )


async def _record_started(context: TicketAgentContext, search_id: uuid.UUID) -> None:
    """写入 knowledge_search_started；同步聊天没有 Run，直接跳过。"""

    if context.run_id is None or context.attempt is None:
        return
    if context.session_factory is None:
        return
    try:
        async with context.session_factory.begin() as db:
            await run_event_service.record_knowledge_event(
                db,
                context.run_id,
                event_type=RunEventType.KNOWLEDGE_SEARCH_STARTED,
                attempt=context.attempt,
                knowledge_search_id=search_id,
                execution_token=context.execution_token,
            )
    except Exception:  # noqa: BLE001 - 事件失败不得影响检索本身
        logger.exception("写入 knowledge_search_started 失败：run=%s", context.run_id)


async def _record_completed(
    context: TicketAgentContext,
    search_id: uuid.UUID,
    *,
    hit_count: int,
    citations: list[dict],
) -> None:
    """写入完成事件，并在同一事务内把引用合并进 Run。

    引用与事件同事务提交：即使后续步骤失败或审批恢复，
    Run 详情仍然能读到这次检索的真实来源。
    """

    if context.run_id is None or context.attempt is None:
        return
    if context.session_factory is None:
        return
    try:
        async with context.session_factory.begin() as db:
            event = await run_event_service.record_knowledge_event(
                db,
                context.run_id,
                event_type=RunEventType.KNOWLEDGE_SEARCH_COMPLETED,
                attempt=context.attempt,
                knowledge_search_id=search_id,
                hit_count=hit_count,
                execution_token=context.execution_token,
            )
            if event is not None and citations:
                await agent_run_service.merge_citations(
                    db,
                    context.run_id,
                    context.tenant_id,
                    citations,
                    attempt=context.attempt,
                )
    except Exception:  # noqa: BLE001
        logger.exception("写入 knowledge_search_completed 失败：run=%s", context.run_id)


async def _record_failed(
    context: TicketAgentContext, search_id: uuid.UUID, error: str
) -> None:
    """写入失败事件；只保存安全摘要。"""

    if context.run_id is None or context.attempt is None:
        return
    if context.session_factory is None:
        return
    try:
        async with context.session_factory.begin() as db:
            await run_event_service.record_knowledge_event(
                db,
                context.run_id,
                event_type=RunEventType.KNOWLEDGE_SEARCH_FAILED,
                attempt=context.attempt,
                knowledge_search_id=search_id,
                error=error[:200],
                execution_token=context.execution_token,
            )
    except Exception:  # noqa: BLE001
        logger.exception("写入 knowledge_search_failed 失败：run=%s", context.run_id)


@tool(args_schema=SearchKnowledgeInput)
async def search_after_sales_knowledge(
    query: str,
    top_k: int = 5,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """检索企业售后知识库（退款/退货/换货/时效等政策），返回可引用片段。"""

    context = runtime.context
    search_id = uuid.uuid4()
    await _record_started(context, search_id)

    try:
        async with context.db_lock, _tool_session(context) as db:
            results = await knowledge_retrieval_service.search(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                query=query,
                top_k=top_k,
            )
            # 返回引用前再次按数据库复核权限与版本有效性。
            citations = await knowledge_retrieval_service.resolve_citations(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                results=results,
            )
    except PermissionError:
        await _record_failed(context, search_id, "知识库权限不足。")
        return _permission_denied()
    except Exception:  # noqa: BLE001 - Embedding/数据库错误统一转为安全结果
        logger.exception("知识库检索失败：run=%s", context.run_id)
        await _record_failed(context, search_id, "知识库检索失败。")
        return {
            "success": False,
            "error": KNOWLEDGE_UNAVAILABLE,
            "error_type": "knowledge_unavailable",
        }

    await _record_completed(
        context, search_id, hit_count=len(results), citations=citations
    )
    # 同步聊天与后台 Run 共用：把引用留在 Context，API/Worker 读取后返回前端。
    for citation in citations:
        context.knowledge_citations[citation["citation_id"]] = citation

    payload_results = [
        {
            "citation_id": f"cit-{item.chunk_id}",
            "chunk_id": str(item.chunk_id),
            "document_id": str(item.document_id),
            "version_id": str(item.version_id),
            "document_title": item.document_title,
            "content": item.content,
            "score": round(item.score, 4),
            "page_number": item.page_number,
            "section_title": item.section_title,
            "chunk_index": item.chunk_index,
        }
        for item in results
    ]

    return {
        "success": True,
        "query": query,
        "count": len(payload_results),
        "results": payload_results,
        "citations": citations,
        "message": NO_EVIDENCE_MESSAGE if not payload_results else None,
    }


KNOWLEDGE_TOOLS = [search_after_sales_knowledge]
