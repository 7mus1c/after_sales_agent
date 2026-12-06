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
知识库权限为 `knowledge:read` / `knowledge:manage`。迁移只做初始授权：
`knowledge:read` 授予已拥有 `ticket:read` 的角色；`knowledge:manage` 只授予
已拥有 `ticket:delete` 的角色（可删除工单视为具备内容管理职责），普通工单
读取角色不会自动获得管理能力，后续可通过既有 RBAC 调整。

知识库的权限模型是 **租户内共享**：同一租户中拥有 `knowledge:read` 的用户
可以读取该租户的全部知识文档，当前不提供文档级 ACL（没有文档授权表）。
列表、详情、下载、检索、引用与 Agent 工具都只按 `tenant_id` + `knowledge:read`
在数据库边界过滤。若未来需要「不同用户只能看部分文档」，必须新增 ACL 表并把
过滤条件下推到检索 SQL，而不是在 API 层做事后过滤。

`ARK_EMBEDDING_DIMENSION` 同时被迁移与运行时读取，数据库 `vector` 列的维度是
建表固化的结构：改 `.env` 不会改变已有列，Worker 启动时会比对实际列维度并
在不一致时拒绝启动；换模型/维度需要新建迁移重建列或重建索引空间。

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