from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI
from sqlalchemy import select

from app.agents.checkpointer import create_checkpointer
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.api.deps import DBSession
from app.api.v1 import api_router
from app.core.tracing import configure_langsmith_tracing
from app.models.tenant import Tenant
from app.services.tenant_service import get_tenant_by_code

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """管理应用级 Agent 资源的生命周期。"""

    # 0. 导出 LangSmith 追踪配置（未配置时保持关闭）。
    configure_langsmith_tracing()

    # 1. 初始化 PostgreSQL Checkpointer（API 与 Worker 进程各自持有一份连接池）
    checkpointer = await create_checkpointer()

    # 2. 初始化 DeepSeek Chat Model 并构建带 Checkpointer 的 Graph
    model = create_ticket_agent_model()
    graph = build_ticket_agent_graph(model, checkpointer=checkpointer.saver)

    # 3. 保存到应用状态，供请求复用；关闭时一起释放连接池
    app.state.ticket_agent_graph = graph
    app.state.ticket_agent_checkpointer = checkpointer

    try:
        yield
    finally:
        await checkpointer.aclose()


app = FastAPI(
    title="After Sales Agent API",
    description="Enterprise After Sales Agent System",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(api_router, prefix="/api/v1")


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "after-sales-agent",
    }


@app.get("/debug/tenant")
async def get_demo_tenant(db: DBSession):
    """
    测试数据库依赖注入：
    查询之前创建的 demo-company 租户。
    """

    tenant = await get_tenant_by_code(
        db=db,
        code="demo-company",
    )

    if tenant is None:
        return {"message": "Tenant not found"}

    return {
        "id": str(tenant.id),
        "name": tenant.name,
        "code": tenant.code,
        "is_active": tenant.is_active,
    }


@app.get("/debug/tenants")
async def get_all_tenants(
    db: DBSession,
):
    """查询全部租户。"""

    # 构建查询语句
    statement = select(Tenant)

    # 执行查询，获取 ORM 结果
    result = await db.execute(statement)

    # 提取所有 Tenant ORM 对象
    tenants = result.scalars().all()

    # 转换成 JSON 可以识别的数据
    return [
        {
            "id": str(tenant.id),
            "name": tenant.name,
            "code": tenant.code,
            "is_active": tenant.is_active,
        }
        for tenant in tenants
    ]
