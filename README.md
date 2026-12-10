# After Sales Agent

企业级售后工单 Agent 系统。

## Project Structure

- backend：Python + FastAPI（API、Agent、Worker、迁移）
- frontend：React + TypeScript + Vite
- docker：本地基础设施（PostgreSQL + pgvector、Redis）与生产编排（compose.production.yml）
- docs：文档
- scripts：开发脚本（统一启动入口 `scripts/dev.sh`）与生产部署脚本（`scripts/deploy.sh`）

## 生产部署（8.22）

使用版本化镜像完整部署：Docker 多阶段构建、生产 Compose、Nginx 反代与 SSE、
GitHub Actions CI、GHCR 镜像发布、数据库独立迁移、Worker 优雅退出、回滚。

```bash
cp .env.production.example .env.production   # 填写必填配置
./scripts/deploy.sh deploy <image_tag>       # 备份 → 迁移 → 部署 → 健康检查
./scripts/deploy.sh rollback <image_tag>     # 应用回滚（不做数据库 downgrade）
```

完整说明见 [docs/8.22-deployment.md](docs/8.22-deployment.md)。

以下本地开发流程不受影响。

## 环境准备

| 依赖 | 说明 |
| --- | --- |
| Docker Desktop | 提供 PostgreSQL 17 + pgvector 与 Redis |
| Python 3.14 + uv | 后端依赖与虚拟环境 |
| Node.js 24.x | 前端（Vite 8 / Vitest 5 需要新版本 Node） |
| make | 统一命令入口 |

根目录 `.env`（已被 `.gitignore` 忽略，不会提交）至少需要：

```dotenv
POSTGRES_DB=
POSTGRES_USER=
POSTGRES_PASSWORD=
POSTGRES_PORT=
DATABASE_URL=postgresql+asyncpg://<user>:<password>@127.0.0.1:<port>/<db>
TEST_DATABASE_URL=postgresql+asyncpg://<user>:<password>@127.0.0.1:<port>/<test_db>
JWT_SECRET_KEY=
DEEPSEEK_API_KEY=
ARK_API_KEY=
ARK_EMBEDDING_ENDPOINT_ID=
```

RAG 的可选参数（切片大小、阈值、并发等）见 `backend/.env.example`。
启动脚本只读取 `.env`，不会写入或覆盖它。

首次安装依赖：

```bash
cd backend && uv sync
cd frontend && npm install
```

## 一条命令启动全部服务

```bash
make dev
```

脚本会依次完成：

1. `docker compose up -d` 启动 PostgreSQL（pgvector）与 Redis；
2. 等待 `pg_isready` 通过、Redis 返回 `PONG`；
3. 执行 `alembic upgrade head`（幂等，不会删除数据）；
4. 启动 API、前端、MCP 物流服务与全部 Worker，并逐个做健康检查；
5. 前台驻留并打印每个服务的名称、PID 与状态。

默认地址：前端 <http://127.0.0.1:5173>，API <http://127.0.0.1:8000/health>，
MCP 物流服务 <http://127.0.0.1:8100/health>。
可用 `FRONTEND_PORT`、`BACKEND_PORT`、`MCP_LOGISTICS_PORT` 覆盖端口。

按 `Ctrl+C` 优雅停止；也可以在另一个终端执行 `make dev-down`。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `make dev` | 启动基础设施 + 迁移 + 全部应用进程（前台驻留） |
| `make dev-down` | 停止本脚本启动的应用进程（不停止容器、不删除数据） |
| `make dev-logs` | 跟随全部服务日志，每段带文件来源标记 |
| `make dev-logs SERVICE=api` | 只跟随某个服务日志 |
| `make dev-status` | 检查基础设施、API、前端与 Worker 状态 |

日志位于 `.dev/logs/<service>.log`，PID 位于 `.dev/pids/`，二者都在
`.gitignore` 中，不会进入仓库；每次启动会清空对应日志文件。

## 服务与真实启动命令

| 服务 | 启动命令（工作目录） | 健康检查 |
| --- | --- | --- |
| api | `.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`（backend） | `GET /health` |
| frontend | `./node_modules/.bin/vite --host 127.0.0.1 --port 5173 --strictPort`（frontend） | `GET /` |
| mcp-logistics-server | `.venv/bin/python -m app.mcp`（backend） | `GET /health`（需与 API 共用数据库） |
| knowledge-worker | `.venv/bin/python -m app.workers.knowledge_ingestion`（backend） | 进程存活 |
| agent-run-worker | `.venv/bin/python -m app.workers.agent_runs`（backend） | 进程存活 |
| outbox-worker | `.venv/bin/python -m app.workers.outbox`（backend） | 进程存活 |
| after-sales-worker | `.venv/bin/python -m app.workers.after_sales`（backend） | 进程存活 |

四个 Worker 都有实际业务依赖，缺一不可：

- **knowledge-worker**：知识库摄取（解析、切片、Embedding、版本切换）；
- **agent-run-worker**：Agent Run 调度、审批超时与恢复任务；
- **outbox-worker**：把 Outbox 事件可靠投递到 RunEvent（否则 Timeline/SSE 不完整）；
- **after-sales-worker**：推进退款、换货、投诉等售后 Workflow。

除 `agent-run-worker` 外，其余 Worker 没有 HTTP 健康端点，`make dev-status` 只做
「进程存活 + PID/命令行校验」，业务是否正常以 `make dev-logs` 中的日志为准。
`agent-run-worker` 在 8.21 之后额外监听 `127.0.0.1:9101` 的 `/metrics` 与 `/healthz`
（`OBSERVABILITY_WORKER_METRICS_HOST` / `PORT` 可改）。

## 8.18 复杂投诉研判与 MCP 扩展

普通订单、物流、政策咨询与简单投诉继续走原有单 Agent LangGraph；
只有确定性路由判定为「复杂投诉」时，才会在进入原图之前执行多 Agent 研判：

```text
User Message
  → classify_complaint_request（确定性路由）
  → 非复杂：原 Ticket Agent 单图（行为不变）
  → 复杂：Deep Agents Supervisor
        ├─ policy_subagent（只读，复用 search_after_sales_knowledge）
        └─ logistics_subagent（只读，通过 MCP Client 调独立 MCP Server）
     → 结构化 HandoffResult → 服务端证据校验
     → 结构化研判报告注入原 Ticket Agent（标记为不可信数据）
     → 原 Ticket Agent 生成最终回答
```

关键约束：

- 研判只做分析与建议，不执行退款、换货、投诉升级等写操作；
- 子 Agent 工具为显式白名单，Policy 只有知识库检索、Logistics 只有物流查询；
- 引用必须能对上真实 `citation_id/document_id/chunk_id`，物流证据必须能对上
  本次 MCP 成功查询账本，否则证据被剔除并把交接降级为 `partial`；
- 子 Agent 文本按不可信数据处理，检测到指令覆盖会移除并标记 `injection_suspected`；
- 研判报告只以 JSON 数据注入主 Agent，且长度受限，不携带运行时对象。

### 独立 MCP Server

- 传输：MCP Streamable HTTP，独立进程，默认 `http://127.0.0.1:8100/mcp`；
- 工具：`get_order_logistics(order_id)`，只读，复用 `order_service.query_logistics`；
- 身份：`Authorization: Bearer <短期内部签名 Token>`，密钥为独立的
  `MCP_INTERNAL_TOKEN_SECRET`（至少 32 字符，不得复用用户 JWT 密钥）；
- 令牌包含 `iss/aud/sub/tenant_id/scope/run_id/attempt/exp/jti`，服务端校验签名、
  issuer、audience、过期时间，并回查数据库确认用户有效、租户匹配、具备
  `order:read`；
- 工具参数只允许 `order_id`；`tenant_id/user_id/permission` 等一律来自令牌，
  伪造参数不会改变真实身份；
- 启动前必须配置密钥，否则进程拒绝启动（fail closed）。

```bash
cd backend
MCP_INTERNAL_TOKEN_SECRET="<至少 32 字符随机串>" .venv/bin/python -m app.mcp
```

`make dev` 已把该服务纳入统一启动、健康检查与停止管理；日志位于
`.dev/logs/mcp-logistics-server.log`。

### LangSmith

在 `.env` 配置：

```dotenv
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=...
LANGSMITH_PROJECT=after-sales-agent
```

API 与 Worker 启动时会导出环境变量；业务 `run_id` / `attempt` / 组件名会写入
Trace Metadata，可在一条 Trace 中看到 Ticket Agent、投诉研判 Supervisor、
两个 Subagent、MCP Tool 与模型调用。默认只应使用合成数据验收，避免把真实客户
数据发送到外部 Trace 服务。

### 单 Agent / 多 Agent 对比评估

```bash
cd backend
.venv/bin/python -m evaluation.multi_agent.runner --help
```

评估脚本与指标口径见 `backend/evaluation/multi_agent/README.md`；
报告区分 Mock 结构与真实模型结果，不虚构成功率或成本。

## 8.21 项目级可观测性

Trace、Metrics、Logs 三件套与 Grafana 统一展示，全部本地可运行。完整说明见
[docs/8.21-observability.md](docs/8.21-observability.md)。

```text
API / Worker ──OTLP(4318)──→ otel-collector ──→ Tempo（Trace）
                                  └──────────→ Loki（结构化日志，/otlp）
Prometheus ──scrape──→ API /metrics、Worker 127.0.0.1:9101/metrics、Collector、Tempo、Loki
Grafana ──→ Prometheus + Loki + Tempo（预置 after-sales-observability Dashboard）
```

| 命令 | 作用 |
| --- | --- |
| `make obs-up` | 启动观测栈（Collector / Tempo / Prometheus / Loki / Grafana） |
| `make obs-status` | 查看容器状态与 Grafana/Prometheus 可达性 |
| `make obs-logs SERVICE=tempo` | 跟随某个观测组件日志 |
| `make obs-down` | 停止观测栈（保留数据卷） |

启用方式：在 `.env` 或启动命令中加入 `OBSERVABILITY_TRACING_ENABLED=true`，
默认端点 `OBSERVABILITY_OTLP_ENDPOINT=http://127.0.0.1:4318`。**关闭时不影响业务**，
观测栈整体不可用时 API 与 Worker 仍能正常执行。

- **Trace 传播**：API 创建 Run 时把 W3C `traceparent` 写入 `agent_runs`，Worker 领取
  后以它为父上下文开启 `run.execute` / `run.recover`，因此 API 请求与 Worker 执行
  共享同一个 `trace_id`；崩溃恢复、审批恢复同样是同一 Trace 的子 Span。
- **按 Run ID 定位**：Grafana → Tempo → Search 用 `run_id` 属性检索，或在 Loki 用
  `{service_name="after-sales-agent-worker"} | json | run_id="<id>"` 查日志；日志行里
  同时带 `trace_id`，可与 Tempo 互相跳转。
- **端点**：API `GET /health/live`、`GET /health/ready`（依赖不可用时 503）、
  `GET /metrics`；Worker `GET /healthz`、`GET /metrics`（:9101）。
- 日志固定字段：`timestamp`、`level`、`service`、`environment`、`request_id`、
  `trace_id`、`span_id`、`run_id`、`tenant_id`、`attempt`、`event`、`message`，
  敏感字段在写入前统一脱敏。

## 生命周期与安全

- **只管理自己的进程**：PID 文件记录 `pid|进程启动时间|命令行特征`，停止前二次
  校验，避免 PID 复用后误杀用户手工启动的进程。
- **并发保护**：启动与停止共用一把锁，同一时间只允许一个实例执行；启动进行中再次
  执行 `make dev` 或 `make dev-down` 会明确提示并退出，不会重复启动服务，也不会
  误删对方的 PID 文件。
- **不完整环境不静默成功**：七个应用进程中只有部分存活时，`make dev` 会报告缺失
  清单并要求先执行 `make dev-down`，不会覆盖仍在运行进程的 PID 文件。
- **启动阶段可中断**：`INT` / `TERM` / `HUP` 会停止后续启动、清理本次已拉起的进程
  与子进程、删除本次 PID 文件并释放锁，分别以 130 / 143 / 129 退出，不会伪装成
  启动成功。
- **优雅停止**：先向进程树发送 `SIGTERM`，等待 10 秒仍未退出的再发送 `SIGKILL`。
- **不碰数据**：不执行 `docker compose down -v`，不停止容器，不删除任何卷；
  `make dev-down` 只停止应用进程。
- **异常收敛**：终端关闭、任一子进程退出、启动过程中断，脚本都会清理全部子进程，
  不留孤儿进程；启动失败时打印该服务日志尾部并返回非零退出码。
- **幂等**：已有实例运行时再次执行 `make dev` 只提示当前状态，不会重复启动 Worker。
- **端口冲突**：启动前检查 8000 / 5173 / 8100，被其他进程占用时直接报错并给出排查命令。

## 启动失败排查

```bash
make dev-status                 # 先看整体状态
make dev-logs SERVICE=api       # 看具体服务日志
```

常见原因：

1. **Docker 未启动**：先打开 Docker Desktop，`docker info` 应能成功。
2. **数据库未就绪或迁移失败**：手动执行 `cd backend && .venv/bin/alembic upgrade head`。
3. **端口被占用**：`lsof -nP -iTCP:8000 -sTCP:LISTEN`，释放端口或设置 `BACKEND_PORT`。
4. **前端依赖缺失**：`cd frontend && npm install`。
5. **`.env` 缺配置**：脚本会直接提示缺少哪个文件；对照上面的变量清单补齐。
6. **残留 PID 文件**：直接执行 `make dev-down`，会清理陈旧 PID。

## 独立启动（不使用统一脚本）

基础设施：

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d
```

后端 API：

```bash
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

知识库摄取 Worker（与 API 解耦，需要单独启动）：

```bash
cd backend
uv run python -m app.workers.knowledge_ingestion
```

其余 Worker：

```bash
cd backend
uv run python -m app.workers.agent_runs
uv run python -m app.workers.outbox
uv run python -m app.workers.after_sales
```

前端：

```bash
cd frontend
npm install
npm run dev
```

## RAG 配置与评估

必须提供 `ARK_API_KEY` 与 `ARK_EMBEDDING_ENDPOINT_ID`；`ARK_EMBEDDING_DIMENSION`
已由真实 Endpoint Smoke Test 确认（2048），更换模型或接入点后必须重新确认并
新建索引空间。`ARK_EMBEDDING_DIMENSION` 同时被迁移与运行时读取，数据库 `vector`
列的维度是建表固化的结构：改 `.env` 不会改变已有列，Worker 启动时会比对实际
列维度并在不一致时拒绝启动。

知识库权限为 `knowledge:read` / `knowledge:manage`。迁移只做初始授权：
`knowledge:read` 授予已拥有 `ticket:read` 的角色；`knowledge:manage` 只授予
已拥有 `ticket:delete` 的角色（可删除工单视为具备内容管理职责），普通工单
读取角色不会自动获得管理能力，后续可通过既有 RBAC 调整。

知识库的权限模型是 **租户内共享**：同一租户中拥有 `knowledge:read` 的用户
可以读取该租户的全部知识文档，当前不提供文档级 ACL（没有文档授权表）。
列表、详情、下载、检索、引用与 Agent 工具都只按 `tenant_id` + `knowledge:read`
在数据库边界过滤。若未来需要「不同用户只能看部分文档」，必须新增 ACL 表并把
过滤条件下推到检索 SQL，而不是在 API 层做事后过滤。

检索基线可用真实数据重复运行：

```bash
cd backend
uv run python -m app.knowledge.evaluation --tenant-id <UUID> --user-id <UUID>
```

## 前端页面

- `/knowledge`：知识库列表
- `/knowledge/upload`：上传
- `/knowledge/:documentId`：详情、版本、切片与引用定位
