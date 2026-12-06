# After Sales Agent

企业级售后工单 Agent 系统。

## Project Structure

- backend: Python + FastAPI
- frontend: React + TypeScript
- docker: Infrastructure
- docs: Documentation
- scripts: Scripts

## Backend

cd backend

uv sync
alembic upgrade head
uv run uvicorn app.main:app --reload

知识库摄取 Worker 需要单独启动（与 API 解耦）：

```bash
cd backend
uv run python -m app.workers.knowledge_ingestion
```

RAG 配置见 `backend/.env.example`：必须提供 `ARK_API_KEY` 与
`ARK_EMBEDDING_ENDPOINT_ID`；`ARK_EMBEDDING_DIMENSION` 已由真实 Endpoint
Smoke Test 确认（2048），更换模型或接入点后必须重新确认并新建索引空间。
知识库权限为 `knowledge:read` / `knowledge:manage`，迁移会为已有
`ticket:read` 角色自动授权，后续可通过既有 RBAC 调整。

检索基线可用真实数据重复运行：

```bash
cd backend
uv run python -m app.knowledge.evaluation --tenant-id <UUID> --user-id <UUID>
```

## Frontend

cd frontend

npm install
npm run dev

知识库页面：`/knowledge`（列表）、`/knowledge/upload`（上传）、
`/knowledge/:documentId`（详情、版本、切片与引用定位）。