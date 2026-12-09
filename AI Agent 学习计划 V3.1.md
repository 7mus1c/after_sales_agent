# AI Agent 学习计划 V3.1（项目驱动 · 企业级开发方向）

> **目标岗位：** Python 方向 AI Agent / AI 应用开发工程师（中大型互联网企业、AI 应用团队）  
> **核心目标：** 具备独立设计、开发、测试和交付企业级 Agent 应用的能力。  
> **主线项目：** 企业级售后工单 Agent + 执行轨迹控制台。  
> **学习原则：** 项目驱动、循序渐进、理论与代码实践结合；不安排固定学习时间；算法单独安排，不纳入本计划。

---

## 1. 学习目标与能力定位

完成本计划后，应能够：

1. 使用 Python 构建稳定、可维护的后端服务。
2. 理解 LangChain、LangGraph、Deep Agents 等框架的核心机制，而不只是会调用 API。
3. 能够设计并实现 ReAct、Reflection、Plan-and-Execute 等 Agent 模式。
4. 能够构建企业级 RAG，包括数据摄取、检索、重排、权限过滤和评估优化。
5. 能够将 Agent 接入真实业务系统，处理身份认证、权限、审批、幂等、持久化和异常恢复。
6. 能够通过日志、Tracing、执行事件和评估数据定位 Agent 问题。
7. 能够独立完成一个可运行、可演示、可解释的企业级 Agent 项目。
8. 能够围绕项目进行技术选型、架构设计、问题排查和面试表达。

## 2. 学习与实践原则

- **严格按目录推进：** 不随意删减或调换计划中的核心知识点。
- **项目贯穿始终：** 以售后工单 Agent 为主线，学习到相关知识时逐步落地。
- **先理解再扩展：** 先建立清晰心智模型，再进入代码、源码和工程细节。
- **每个主题都有笔记：** 每个知识主题形成可复用的 Markdown 技术笔记。
- **区分理论与实践：** 讲解完成不等于代码实践完成；每项实践需要有运行结果或验收记录。
- **重视工程取舍：** 不只记录“怎么做”，还要说明为什么这样做、有什么代价、什么情况下不适合。
- **不安排学习时长：** 学习节奏由自己决定。
- **算法不纳入主线：** 算法与数据结构自行安排，不占用本计划章节。

## 3. 前置基础与工程能力

以下内容作为进入 Agent 工程学习的基础。已经掌握的部分以查漏补缺和项目应用为主，不必机械重复。

### 3.1 Python 基础与进阶

- Python 基础语法、数据类型、控制流程
- 函数、参数、作用域、闭包
- 列表、字典、集合、推导式
- 面向对象、继承、组合、抽象
- 异常处理与自定义异常
- 迭代器、生成器、装饰器
- 类型标注、泛型、Protocol
- 上下文管理器
- 模块、包与导入机制
- 虚拟环境、依赖管理
- asyncio 异步编程基础

### 3.2 Python 工程基础

- 项目目录组织与分层
- 配置管理与环境变量
- 日志记录
- 单元测试与 pytest
- Git 分支、提交与协作流程
- 代码规范与 Ruff
- 类型检查与 mypy
- 依赖锁定与可复现环境
- 基础调试与异常定位

### 3.3 异步与并发基础

- Event Loop 的作用
- Coroutine、Task、Future
- `async` / `await` 的运行机制
- I/O 密集型与 CPU 密集型任务
- `asyncio.gather`
- `TaskGroup`
- 超时、取消与异常传播
- Semaphore、Lock
- 异步任务的生命周期管理
- 避免在异步服务中执行阻塞操作

---

# 4. Deep Agents

## 4.1 Deep Agents 基础认知

- 什么是 Deep Agents
- Deep Agents 解决的问题
- Deep Agents 与普通 Agent 的区别
- Deep Agents 与 LangChain 的关系
- Deep Agents 与 LangGraph 的关系
- Deep Agents 的整体架构
- Deep Agents 的核心运行机制
- Deep Agents 适合与不适合的业务场景

## 4.2 Deep Agents 核心 API 与运行机制

- Agent 的创建方式
- Model 配置
- Tools 配置
- System Prompt 配置
- Agent 执行入口
- Agent 输入与输出
- Agent 执行循环
- Tool Calling 的触发与返回
- 消息状态与执行状态
- 流式执行
- 错误处理与运行限制
- 如何将 Agent 封装为业务服务

## 4.3 Planning 与任务分解

- Planning 的作用
- 任务分解的基本思路
- 复杂任务与简单任务的区别
- 计划生成与计划执行
- 计划结果如何影响后续步骤
- 计划失败与重新规划
- 任务进度与状态管理
- 企业业务中的任务分解

## 4.4 Subagents

- Subagents 的定义方式
- Subagents 的运行机制
- 主 Agent 与子 Agent 的上下文隔离
- 如何向子 Agent 传递参数
- 子 Agent 如何返回执行结果
- 同步与异步 Subagents
- Subagents 的任务委派
- Subagents 的错误处理
- Subagents 的并发与资源控制
- Subagents 的适用场景与边界

## 4.5 Filesystem 与 Backend

- Deep Agents 文件系统能力
- 文件读写与目录操作
- Backend 的作用
- 不同 Backend 的职责与区别
- State Backend 与持久化存储的关系
- 文件系统与业务数据库的边界
- 文件访问权限与安全控制
- 企业项目中的文件存储设计

## 4.6 Skills

- Skill 的定义与作用
- Skill 与 Tool 的区别
- Skill 的组织方式
- Skill 的加载与调用机制
- Skill 如何描述业务流程和操作规范
- Skill 的复用与版本管理
- Skill 的权限和安全边界
- 企业业务中的 Skill 设计

## 4.7 Memory

- Memory 解决的问题
- 短期记忆与长期记忆
- 对话状态与长期用户记忆的区别
- Memory 的读写机制
- 记忆提取、更新与检索
- 记忆冲突与过期处理
- 多用户、多租户记忆隔离
- 隐私、删除与审计
- 企业项目中的记忆设计

## 4.8 Deep Agents 工程能力补充

- Human-in-the-Loop（HITL）
- Middleware
- Persistence
- Streaming
- Checkpoint 与恢复
- 中断、审批与恢复执行
- Deep Agents 小型综合实验
- 与 LangGraph 原生实现的职责对比

---

# 5. Agent 原理与手写实现

## 5.1 ReAct

- ReAct 的核心思想
- Reasoning 与 Acting 的关系
- Thought、Action、Observation 的循环
- Tool 调用如何进入 Agent Loop
- ReAct 的停止条件
- ReAct 的优点与局限
- 手写一个最小 ReAct Agent

## 5.2 Reflection

- Reflection 解决的问题
- 生成与反思的关系
- 反思结果如何影响下一轮生成
- 自我评估与外部评估
- Reflection 的停止条件
- Reflection 的成本与风险
- 手写一个简单 Reflection 流程

## 5.3 Plan-and-Execute

- Plan-and-Execute 的整体流程
- Planner 与 Executor 的职责
- 计划生成
- 分步执行
- 执行结果反馈
- 计划修订与重新规划
- 与 ReAct 的区别
- 适用场景与工程代价

## 5.4 Workflow vs Agent

- 固定 Workflow 的特点
- Agent 的特点
- 确定性流程与动态决策
- 两种模式的优缺点
- Workflow 中嵌入 Agent
- Agent 中调用固定 Workflow
- 企业业务中的混合架构
- 如何判断一个需求是否真的需要 Agent

## 5.5 上下文管理

- Context 的组成
- 消息历史与当前状态
- Context Window 限制
- 上下文过长的问题
- 历史消息裁剪
- 摘要压缩
- 重要信息保留
- 工具结果管理
- 多 Agent 上下文隔离
- 上下文安全与不可信内容边界

## 5.6 手写 Agent Loop

- Agent Loop 的基本结构
- 模型请求
- 判断是否调用工具
- 工具执行
- Observation 回填
- 循环停止
- 最大迭代次数
- 超时与异常处理
- 工具调用记录
- 手写一个可运行的 Agent Loop

## 5.7 LangChain 与 LangGraph 核心 API 和执行模型

- LangChain Chat Model、消息类型、PromptTemplate 与 MessagesPlaceholder
- Tool 定义、参数 Schema、模型绑定工具与工具结果回传
- 结构化输出与 Pydantic Schema，用于可校验的分类或摘要
- Runnable 的基本抽象
- Runnable 的输入输出约定
- RunnableSequence
- RunnableParallel
- RunnableLambda
- LangGraph State 和状态合并规则
- Node、Edge 与条件路由
- Graph 编译与执行
- `ainvoke` 与 `astream` 的调用方式
- Checkpoint 的作用
- ToolNode 与工具执行流程
- 从调用 API 追踪到核心执行路径
- 结合源码理解框架抽象与运行机制

## 5.8 MCP Server

- MCP 解决的问题
- MCP 的整体架构
- Host、Client、Server 的职责
- Tools、Resources、Prompts
- MCP 请求与响应
- MCP Server 的创建
- MCP Tool 的定义与参数校验
- MCP Server 的本地运行与调试
- MCP 与普通 HTTP API 的区别
- MCP 的认证、授权与安全边界
- 将业务系统能力封装为 MCP Server

---

# 6. RAG 工程深度

## 6.1 RAG 系统架构与数据摄取

- RAG 解决的问题与适用边界
- 离线数据处理与在线问答流程
- 文档数据摄取 Pipeline
- PDF、Word、HTML、Markdown 等文档来源
- 文档解析结果与原始文件管理
- 数据清洗与格式标准化
- 文档更新、删除与重新索引
- 数据摄取任务的失败重试与幂等

## 6.2 文档解析与切片策略

- 文档解析的常见问题
- 固定长度切片
- 递归字符切片
- 按标题和结构切片
- 语义切片
- Parent-Child Chunk
- Chunk 大小与重叠
- 不同文档类型的切片策略
- 切片质量检查

## 6.3 Chunk 元数据设计

- Chunk 元数据的作用
- 文档级与 Chunk 级元数据
- 文档 ID、Chunk ID
- 来源、标题、章节与页码
- Tenant ID 与权限字段
- 时间、版本与状态字段
- 元数据过滤
- 元数据与引用溯源
- 元数据设计中的常见错误

## 6.4 向量数据库

- 向量检索的基本原理
- Embedding 的作用
- 向量相似度检索
- 距离度量的基本概念
- pgvector
- Milvus
- Qdrant
- 三种方案的架构与能力对比
- 数据规模、运维成本与团队能力
- 如何为项目选择向量存储方案

## 6.5 BM25 与关键词检索

- 关键词检索解决的问题
- 倒排索引
- BM25 的直观工作方式
- 词频与文档频率
- 文档长度归一化
- BM25 的优点与局限
- 适合关键词检索的业务问题
- 向量检索与 BM25 的差异

## 6.6 Hybrid Search 混合检索

- 混合检索的必要性
- 向量检索与关键词检索的互补关系
- 两路检索的执行流程
- 检索结果合并
- Top-K 与候选集
- 混合检索参数调优
- 不同业务问题的检索策略

## 6.7 RRF 排序融合

- RRF 解决的问题
- 为什么不同检索分数不能直接比较
- 排名融合的直观思路
- RRF 的执行步骤
- RRF 参数的含义
- RRF 与分数归一化的区别
- RRF 在 Hybrid Search 中的使用

## 6.8 Reranker 重排序

- 初次检索与重排序的职责
- Reranker 的工作方式
- Cross-Encoder 的基本概念
- 候选文档重排序
- Top-K 选择
- 延迟、成本与效果的权衡
- Reranker 的适用场景
- 检索链路中的位置

## 6.9 Query 优化

- Query Rewrite
- Multi-Query
- Query Decomposition
- HyDE 的基本思想
- 查询扩展与关键词补充
- 多查询结果合并
- 查询优化的成本与延迟
- 如何避免查询改写改变用户原意

## 6.10 权限过滤与多租户 RAG

- 为什么 RAG 必须做权限控制
- Tenant 级数据隔离
- 用户、角色与文档权限
- 检索前过滤
- 检索后权限校验
- 元数据过滤条件
- 防止跨租户数据泄漏
- 权限变更与索引同步
- RAG 权限测试

## 6.11 RAG 评估集与指标

- 为什么需要 RAG 评估
- 评估问题集构建
- 标准答案与参考文档
- 检索评估与生成评估
- Recall@K
- MRR
- nDCG
- Faithfulness
- Answer Relevance
- Context Precision / Context Recall
- 人工评估与自动评估
- 评估集版本管理

## 6.12 消融实验与系统优化

- 消融实验解决的问题
- 建立基线系统
- 一次只改变一个关键因素
- 对比切片策略
- 对比向量检索与混合检索
- 对比 Reranker
- 对比 Query 优化
- 记录效果、延迟与成本
- 根据实验结果做技术取舍
- 建立可重复的 RAG 优化流程

---

# 7. Python 后端工程化

## 7.1 FastAPI 核心机制与 Agent API 设计

- FastAPI 的定位与核心依赖
- Starlette 与 Pydantic 的职责
- HTTP 方法与接口设计
- Path、Query、Body 参数
- Pydantic 请求与响应模型
- Request 与 Response
- Depends 依赖注入
- APIRouter 路由组织
- Router / Service 分层
- Agent Service 集成
- Agent API 资源设计
- `async def` 与 `def`
- lifespan 生命周期管理

## 7.2 SSE 与 Agent 流式响应

- SSE 的定义与工作方式
- SSE 与 WebSocket 的区别
- SSE 消息格式
- FastAPI StreamingResponse
- 浏览器 EventSource
- POST 创建任务与 GET 订阅事件
- Agent 统一事件协议
- Token 事件与执行轨迹事件
- 断线重连与 Last-Event-ID
- 事件持久化、顺序与去重
- 心跳、代理缓冲与连接管理
- 断连与 Agent 任务取消的关系

## 7.3 FastAPI 异步并发与任务管理

- asyncio 在 FastAPI 中的作用
- Event Loop 与协程调度
- 并发执行模型
- `gather` 与 `TaskGroup`
- 超时、取消与异常处理
- Semaphore 与并发预算
- 阻塞代码的影响
- 模型调用与工具调用并发
- BackgroundTasks 的能力边界
- Agent Run 与 HTTP 请求生命周期分离
- 长任务管理与取消接口
- 背压与资源限制

## 7.4 PostgreSQL 数据建模与事务

- PostgreSQL 在系统中的职责
- 关系型数据建模
- 主键、外键与约束
- UUID、JSONB、TIMESTAMPTZ
- 核心业务表设计
- 索引与复合索引
- EXPLAIN ANALYZE
- ACID
- MVCC
- 事务隔离级别
- 行级锁与乐观锁
- 多租户数据隔离
- Transactional Outbox

## 7.5 SQLAlchemy 2.x

- SQLAlchemy 的整体组成
- ORM、Core 与数据库驱动的关系
- DeclarativeBase
- Mapped 与 mapped_column
- Model 与数据库表
- ForeignKey 与 relationship
- `select()` 查询风格
- Session 与 AsyncSession
- Engine 与连接池
- async_sessionmaker
- add、flush、commit、rollback
- 事务上下文与事务边界
- CRUD 操作
- 关联查询与加载策略
- N+1 问题
- FastAPI Depends 集成
- AsyncSession 并发使用边界
- Agent 业务中的数据库访问设计

## 7.6 Alembic 数据库迁移

- Alembic 的作用
- Model 与 Migration 的区别
- Revision 与版本链
- alembic_version
- Alembic 项目初始化
- env.py 与 target_metadata
- 数据库连接配置
- autogenerate
- 人工检查迁移脚本
- upgrade 与 downgrade
- 常用迁移命令
- Schema Migration 与 Data Migration
- 大表安全迁移
- 多环境迁移与 CI/CD
- 生产迁移策略
- Alembic 与第三方组件迁移的边界

## 7.7 PostgresSaver 与 Agent 状态持久化

- 业务数据与 Agent 状态的区别
- Checkpoint 的作用
- Thread ID
- PostgresSaver 的职责
- Checkpoint 表初始化
- Graph 与 Checkpointer 集成
- 中断与恢复执行
- Agent Run 与 Thread 的映射
- Checkpoint 的安全隔离
- 状态清理与保留策略

## 7.8 Redis 缓存与分布式协调

- Redis 的定位
- 缓存、协调与计数场景
- redis-py 异步客户端
- 连接池与生命周期
- Cache Aside
- 缓存更新与失效
- TTL
- SET NX EX
- 分布式锁的基本原理
- 锁的过期与安全释放
- 限流与短期计数
- Redis 与数据库幂等的边界

## 7.9 JWT 身份认证

- 身份认证解决的问题
- JWT 的组成
- Header、Payload、Signature
- 常见 Claims
- Token 签发与验证
- Bearer Token
- FastAPI 身份认证依赖
- 密码哈希
- Access Token 与 Refresh Token
- Token 过期与撤销
- JWT 与数据库用户状态校验
- 多租户身份上下文

## 7.10 RBAC 权限控制

- 认证与授权的区别
- User、Role、Permission
- 用户与角色关系
- 角色与权限关系
- 权限码设计
- FastAPI 权限依赖
- 401 与 403
- 操作权限与数据范围权限
- Agent 工具调用的后端授权
- 敏感操作审批

## 7.11 多租户后端架构

- 多租户的定义与隔离目标
- Tenant、User 与业务数据关系
- Tenant 上下文建立
- 从认证身份确定租户
- 查询层 tenant_id 过滤
- 复合外键与约束
- PostgreSQL RLS 的基本思路
- Redis Key 的租户隔离
- RAG 数据隔离
- Agent Checkpoint 隔离
- MCP 与工具调用的租户边界
- 多租户安全测试

## 7.12 Prompt Injection 防护与审计

- Prompt Injection 的威胁模型
- 用户输入与检索内容的不可信边界
- 间接 Prompt Injection
- 系统指令与外部数据分离
- Tool Allowlist
- 参数校验
- 最小权限
- 敏感操作人工审批
- 后端强制授权
- 敏感信息保护
- Agent 执行审计
- 攻击测试与安全回归

## 7.13 Docker 容器化

- Docker 的作用
- Image 与 Container
- Dockerfile
- 常用构建指令
- 镜像构建与运行
- .dockerignore
- Docker Compose
- API、Worker、PostgreSQL、Redis 服务编排
- 容器网络与服务名
- Volume 与数据持久化
- 环境变量与密钥管理
- 容器安全基础

## 7.14 CI/CD 自动化

- CI 与 CD 的区别
- 自动化检查流程
- Ruff
- mypy
- pytest
- 数据库与 Redis 测试服务
- GitHub Actions
- Workflow、Job、Step、Runner
- Secrets
- Docker 构建检查
- 数据库迁移测试
- 发布流程中的迁移任务
- 前端 lint、TypeScript 检查和生产构建
- 按提交标记镜像、部署测试环境、发布后验证和应用版本回退

## 7.15 日志、Tracing、OpenTelemetry 与 K8s 概念

- Logs、Traces、Metrics
- Python `logging`、`dictConfig`、日志级别与标准输出
- 结构化 JSON 日志、请求上下文、异常栈和敏感字段脱敏
- Trace 与 Span
- Request ID、Trace ID、Run ID
- OpenTelemetry
- OpenTelemetry Collector
- OTLP 导出、跨进程上下文传播和结构化日志关联
- Grafana 查询和展示可观测数据，Tempo 存储链路，Prometheus 存储指标，Loki 存储日志
- FastAPI 自动埋点
- Agent、LLM、RAG、Tool、DB 的 Span
- 执行轨迹与可观测性
- Kubernetes Cluster、Node、Pod
- Deployment 与 Service
- Docker Compose 与 Kubernetes 的区别
- K8s 基础部署与运维概念

## 7.16 LangSmith 与 LLM 可观测性

- LangSmith 的定位与解决的问题
- LangSmith 与 OpenTelemetry 的关系与边界
- Tracing 的核心概念：Trace、Run、Span
- LANGSMITH_TRACING 环境变量与 LangChain/LangGraph 自动埋点
- Trace 树的解读：Graph、Node、Model、Tool 调用层级
- Prompt、输入输出与 Token 用量查看
- Run 复现与 Playground 调试
- 数据集与评估实验（Dataset / Experiment）
- 回调方式埋点与环境变量埋点的区别
- LangSmith 调试 Trace 与业务 Run 事件的关联
- 数据脱敏、留存与自托管

---

# 8. 企业级售后工单 Agent 项目实战

## 8.1 项目目标

构建一个能够处理真实售后业务的企业级 Agent 系统，并提供执行轨迹控制台。项目不以“能聊天”为完成标准，而以业务流程可靠、权限边界清楚、执行可追踪、异常可恢复、效果可评估为目标。

## 8.2 业务角色

- **客户：** 提交工单、咨询售后政策、查询订单物流、查看处理进度。
- **客服：** 查看和处理工单、补充信息、跟进 Agent 建议。
- **主管：** 处理投诉升级、审批退款等敏感操作、查看团队执行情况。
- **管理员：** 管理租户、用户、角色、权限、知识库与系统配置。

## 8.3 核心业务场景

- 售后政策与常见问题咨询
- 订单与物流状态查询
- 退款申请与退款审批
- 换货申请与处理
- 投诉识别与升级
- 人工客服接管
- Agent 失败后的恢复与继续执行

## 8.4 项目需求与架构设计

- 项目需求分析
- 业务角色与权限边界
- 核心业务流程
- 系统功能模块划分
- 整体技术架构
- 核心数据流与执行流
- 项目目录结构
- 开发顺序与验收标准

从现有工单 API 和 LangGraph 单图开始。先验证当前 Agent，接入 LangSmith 并做 React 首版，再实现后台 Run、事件和 SSE 时间线。随后补齐订单物流工具、政策 RAG、Checkpoint 与审批，最后用评估集决定是否引入子 Agent。

## 8.5 工程骨架与基础设施

**当前进度**　FastAPI、配置、PostgreSQL、SQLAlchemy、Alembic、健康检查和 Compose 已有实现。Compose 声明了 Redis 服务，应用侧接入随后台执行的任务投递方案落实。

- 验证本地数据库、迁移和健康检查，完善启动说明。
- 若任务投递采用 Redis，补齐客户端、连接配置与健康检查。

### 8.5.1 应用日志基础

**当前进度**　Agent 模型节点已使用 Python `logging` 记录异常，应用侧的统一结构化配置和集中采集待落地。

- 用标准库 `logging` 和 `dictConfig` 统一 FastAPI、Uvicorn 与后续 Worker 的配置。按环境设置日志级别，容器内输出 JSON 到标准输出。
- 为请求生成并返回 `request_id`。访问和异常日志记录时间、服务、级别、事件、路由、状态码和耗时等适用字段。Run 与 OpenTelemetry 落地后加入对应的 `run_id` 和 `trace_id`。
- 应用侧记录模型异常和必要的错误栈，响应返回通用错误信息。对认证凭据、客户隐私、Prompt 正文和工具输入输出制定脱敏规则，并用测试确认敏感字段未泄漏。
- **阶段验收**　用同一个 `request_id` 找到一次请求的访问日志与对应的模型异常，从日志判断失败位置。

## 8.6 用户、租户与权限系统

**当前进度**　已有 Tenant、User、Role、Permission 模型、JWT 登录和 RBAC 校验。工单服务按租户及用户的数据范围过滤，测试覆盖客户和客服的既有操作。

- 对照客户、客服、主管和管理员的权限矩阵验收。主管审批权限随审批 API 一并实现和测试。
- 将同一套租户和角色约束贯穿 Run、事件订阅、审批和知识库。

## 8.7 工单业务系统

**当前进度**　已有工单创建、列表、详情、更新、分配、删除和状态流转。工单评论与业务操作记录待补。

- 复用现有工单 API 完成首版页面，随客服处理场景补齐评论与操作记录。
- 验证客户能查看自己的工单，客服能按授权处理本租户工单。

## 8.8 Agent 基础执行

**当前进度**　已有 LangGraph 单图、DeepSeek 模型和五个工单工具。异步接口 `POST /api/v1/agent/chat` 在当前 HTTP 请求内等待 Agent 返回结果，由后端认证信息提供用户和租户上下文。图执行已有单元和集成测试代码。

- 用现有图验证对话、工具调用、权限拒绝、失败响应和递归上限。
- 走读现有的 LangChain Prompt、模型与工具调用，以及 LangGraph 状态、节点和条件路由。新增一个需要校验的分类或摘要输出时，练习用 Pydantic 定义结构化结果。
- 首版按当前契约使用通用工单 Agent。需要在工单详情内发起会话时，由后端校验工单归属并绑定工单。
- **阶段验收**　用已认证的客户身份通过 Agent 创建或查询工单，并能在工单 API 中看到对应结果。

## 8.9 LangSmith 接入与 Agent 追踪

**当前进度**　后端已声明 `langsmith` 依赖，仓库中未见项目级追踪配置。

- 在开发环境配置 `LANGSMITH_TRACING`、`LANGSMITH_API_KEY` 和 `LANGSMITH_PROJECT`，用测试工单验证现有 LangGraph 图的自动追踪。
- 查看 Graph、Node、Model 和 Tool 的调用树，在 Playground 或本地复现失败。查看模型提供的延迟和 Token 用量，有可用定价时核对成本。
- 验证 Trace 对话、工具输入输出和元数据的记录范围。按环境管理密钥、脱敏和数据留存。
- 保存脱敏后的成功与失败样例，作为后续评估集的起点。
- 后台 Run 落地后，用业务 `run_id` 关联 LangSmith Trace。业务控制台和审计使用应用自己的 Run 与事件数据。
- **阶段验收**　在 LangSmith 找到一次包含工单工具调用的 Trace，并定位一次失败所在的节点。

## 8.10 React 前端首版

**当前进度**　React 首版已实现，包含登录、工单列表与详情、创建工单和 Agent 对话。已确认在浏览器通过 Agent 创建的工单能在列表中查到。构建和 lint 通过。

- 学习 TypeScript API 类型、React 组件、Props、State、Hooks、路由和表单。用 Vite 代理配置本地前后端联调。
- 封装 REST API 客户端，处理 Bearer JWT、登录过期、加载、空数据和失败状态。
- 实现登录、工单列表、工单详情、创建工单和 Agent 对话。客服操作随对应权限与业务页面接入。
- **阶段验收**　在浏览器登录后能打开工单列表和详情，发起 Agent 对话创建工单，并刷新列表看到新工单。

## 8.11 Agent Run 生命周期与后台执行

**当前进度**　已实现 PostgreSQL 持久队列、独立 Worker、Run 创建、列表、详情、取消和重试。已在 Swagger 完成「提交后关闭页面，再重新打开查询结果」的验收。实战笔记对应第 9 章「Agent Run 生命周期与后台执行」。

- 定义业务 Run 模型和状态流转，记录租户、发起人、适用的工单 ID、结果和错误。
- 增加 Run 创建、列表、详情和取消 API。创建后返回 `run_id`，由独立 Worker 领取任务并建立自己的数据库会话。
- 定义超时、失败、重试和取消规则，验证重复投递与状态更新的幂等性。根据任务投递方案接入基础设施。
- **阶段验收**　创建 Run 的 HTTP 请求返回后，Worker 能独立完成执行。重新打开页面仍能查询结果。

## 8.12 Run Event、SSE 与首版时间线

- 定义 Run Event 的类型、序号、时间、Run 关联和可展示字段。先记录 Run 状态、步骤及工具开始、完成和失败，随功能上线增加 Token、RAG 检索和审批事件。
- 按租户和 Run 权限查询历史事件，并通过 FastAPI 的 SSE 接口订阅。学习 SSE 与 WebSocket 的适用场景、心跳和代理缓冲。
- 浏览器复用现有 Bearer 鉴权，用 `fetch` 读取 SSE 响应。记录最后收到的事件 ID，重连时发送 `Last-Event-ID`，按事件序号补齐和去重。
- 前端首版使用 React、REST 和自定义 SSE Hook。`@langchain/react` 的 `useStream` 留作选修，适合对接支持其协议的 Agent Server，或通过 `AgentServerAdapter` 映射自定义后端的命令和事件。
- 在 React 增加 Run 列表、详情和时间线。展示步骤状态、工具摘要、错误及耗时。
- **阶段验收**　手动断开订阅再连接，时间线接上断开期间的事件，后台 Run 持续执行。

## 8.13 业务工具与售后工作流

- 从现有工单工具出发，增加一个订单或物流查询工具，接入单图的意图路由。复用服务层做参数校验、授权、错误处理、超时和审计。
- 用明确的 Workflow 处理退款与换货申请、投诉升级和人工接管。退款资金动作在审批流程完成后接通。
- 随业务场景补充其余工具、写操作幂等与重试，验证工具契约及权限边界。
- **阶段验收**　Agent 能按意图调用一个订单或物流工具，返回结果并在 Run 时间线中留下工具事件。

## 8.14 RAG 知识库系统

- 用少量售后政策文档完成解析、切片、元数据、Embedding 和向量检索。首版可用仓库 Compose 已选的 pgvector 镜像。
- 先在检索中落实租户和文档权限，返回可追溯引用。将政策查询接入现有 Agent 工具和页面。
- 用小型问答集记录检索与引用基线，再实验 BM25、混合检索、RRF、Reranker 和 Query 优化。
- **阶段验收**　能回答一个有依据的售后政策问题，页面可查看引用来源，跨租户检索用例通过。

## 8.15 LangGraph Checkpoint 与恢复

- 配置 PostgreSQL checkpointer，在异步执行路径使用 `AsyncPostgresSaver`。明确业务 `run_id` 与 LangGraph `thread_id` 的关联。
- 从 Checkpoint 恢复图状态，由业务 Run 记录执行状态，并由任务投递机制触发需要继续执行的任务。
- 验证 Worker 重启后的恢复、外部写操作的幂等性及过期状态清理。
- **阶段验收**　通过测试中断一条流程，重启 Worker 后用原有线程恢复，关键写操作只执行一次。

## 8.16 人工审批与前端审批页

- 在敏感操作前用 LangGraph `interrupt()` 暂停，保存业务审批记录。主管通过审批 API 提交决策，再由 Worker 用原 `thread_id` 恢复。
- 实现通过、拒绝、撤销和超时。测试重复审批、未授权审批、重复恢复及写操作幂等。
- 在控制台展示审批待办、决策记录与审批后的 Run 状态。
- **阶段验收**　退款流程暂停后，已授权主管能在浏览器审批并继续。拒绝路径结束，审计记录可查询。

## 8.17 执行轨迹控制台扩展

- 增加 Tool 调用摘要、RAG 检索与引用详情、审批记录、错误重试信息及 Token 与耗时统计。
- 增加历史轨迹回放及授权的 Checkpoint 状态查看。将从历史状态分叉执行作为进阶练习。
- **阶段验收**　从一条历史 Run 可以还原步骤顺序、查看引用和审批结果，并按权限访问对应详情。

## 8.18 多 Agent 协作与 MCP 扩展

- 在单图业务流程有测试和评估基线后，选一个边界清楚的子任务实践 Subagent，例如独立的售后政策查询。
- 将第 4 章的 Deep Agents 实验接入复杂投诉研判。复用物流和政策查询工具，验证任务规划、子 Agent 委派、带来源的交接摘要和 LangSmith 调用树。
- 比较单图与子 Agent 的任务完成率、延迟、调用成本和排障难度，记录是否采用。
- 在已有稳定工具契约上实践跨服务 MCP 调用、权限控制与失败处理。

## 8.19 安全与审计回归

- 在各功能上线时验证对应的租户隔离、工具权限、敏感字段处理和幂等性。
- 发布前回归测试外部内容对 Agent 行为的影响、越权工具调用、跨租户数据访问、敏感数据泄漏、审批校验和工具参数校验。
- 将退款、审批决定和关键工单操作作为业务审计持久化到 PostgreSQL。记录租户、操作者、动作、对象、时间、结果及适用的 `run_id`，查询按租户与角色授权。
- 核对业务 Run、工具操作、审批决定和审计记录是否能关联查询。

## 8.20 Agent 评估与优化

- 完成 LangSmith 追踪后收集首批工单样例，随后随业务场景补充路由、工具、RAG 和审批样例。
- 在 LangSmith Dataset 与 Experiment 中记录基线并比较 Prompt、模型和检索策略。用自建测试持续验证后端权限、状态流转和幂等。
- 记录意图识别、工具选择和参数正确率、RAG 检索与引用质量、答案质量、任务完成率、人工接管率、延迟及成本。
- 
## 8.21 项目级可观测性实战

- 先为现有 FastAPI 接入 OpenTelemetry。Worker 落地后，将 Trace Context 随任务传递，关联 API 请求、任务投递、Worker 执行和数据库调用。结构化日志带上适用的 `trace_id` 和业务 `run_id`。
- 用 Docker Compose 搭建本地观测环境。应用通过 OTLP 向 OpenTelemetry Collector 发送链路和指标。Collector 采集容器标准输出中的结构化日志，分别将链路、指标和日志导向 Tempo、Prometheus 和 Loki。
- 在 Grafana 查询集中日志。用服务和环境作为 Loki 标签，以 `request_id`、`trace_id` 和 `run_id` 等字段过滤，配置日志保留期。
- 在 Grafana 查看 API 请求量、错误率和 p95 延迟，以及 Worker 失败率、队列等待时间和 SSE 连接数。需要定位浏览器端错误或页面延迟时，再接入前端遥测。
- 用 OpenTelemetry 和 Grafana 排查跨服务故障，用 LangSmith 查看模型、Prompt、工具调用和评估结果。需要从系统链路转到 Agent 调试时，通过业务 `run_id` 关联。
- **阶段验收**　从浏览器发起一次 Run，在 Grafana 查看关联的 API、Worker 和数据库链路。模拟一次 Worker 失败，从指标和链路定位后，通过 `trace_id` 查到对应日志。

## 8.22 CI/CD、前端与后端部署

- 在 GitHub Actions 的 PR 流程运行后端 lint、pytest 和数据库迁移检查，以及前端 lint 和生产构建。
- 用 Vite 产出前端静态文件并通过反向代理提供访问。配置 SPA 路由回退、HTTPS、API 转发和 SSE 转发，验证浏览器刷新详情页与 SSE 重连。
- 构建 API 和 Worker 镜像，配置 PostgreSQL、所需的 Redis 服务、环境变量、密钥、健康检查、日志和追踪。
- 在 CI 通过后，发布带版本的镜像和前端产物到测试环境。执行迁移与发布后验证，并演练应用版本回退，明确数据库迁移的兼容策略。
- 交付本地启动方式、演示流程和常见故障排查说明。
- **阶段验收**　一次发布能部署前端、API 和 Worker。在测试环境的浏览器完成登录、工单查询、发起 Run 和事件重连，并演示应用回退。


## 8.23 项目最终验收标准

- 用户可从浏览器登录、创建和查询工单、发起 Agent 对话。角色授权和租户隔离贯穿工单、Run、事件、审批和 RAG。
- Agent 可按意图调用订单或物流工具，RAG 可返回带来源的售后政策答案。
- Run 在 HTTP 请求结束后独立运行，重启后可按设计恢复。SSE 支持重连补齐，控制台可查看和回放执行轨迹。
- 退款执行受后端授权和人工审批约束，审批和写操作可审计。
- 启用追踪的验收环境能从业务 Run 定位 LangSmith Trace，用 Dataset 与 Experiment 进行回归评估。
- 可在 Grafana 查看 API 和 Worker 的运行指标，并用 OpenTelemetry 链路和结构化日志定位一次跨服务执行故障。
- CI 检查覆盖前后端，CD 能发布到测试环境并验证浏览器业务流程，应用具备版本回退路径。

---

# 9. 面试准备与能力表达

## 9.1 Python 与后端基础

- Python 对象与内存管理基础
- GIL 与并发模型
- asyncio 运行机制
- FastAPI 请求处理流程
- 数据库事务与索引
- SQLAlchemy Session 生命周期
- Redis 常见应用
- JWT 与 RBAC
- Docker 与 CI

## 9.2 LLM 与 Agent 原理

- Transformer 与 LLM 基础概念
- Token、上下文窗口与生成
- Prompt 的作用与边界
- Tool Calling
- ReAct
- Reflection
- Plan-and-Execute
- Workflow 与 Agent
- Agent Loop
- 上下文管理
- 多 Agent 协作
- MCP

## 9.3 RAG 系统设计

- RAG 整体架构
- 文档解析与切片
- Embedding 与向量检索
- BM25 与 Hybrid Search
- RRF 与 Reranker
- Query 优化
- 权限过滤
- RAG 评估
- 检索质量与生成质量问题排查

## 9.4 企业级 Agent 系统设计

- Agent 服务架构
- 长任务执行
- 状态持久化与恢复
- 人工审批
- 工具权限与幂等
- 多租户隔离
- 安全防护
- 事件流与执行轨迹
- 可观测性
- 成本、延迟与可靠性权衡

## 9.5 项目讲述与系统设计

- 项目背景与业务问题
- 核心架构图
- Agent 执行流程
- RAG 检索链路
- 数据库设计
- 权限与安全设计
- 人工审批与恢复机制
- 关键技术难点
- 故障案例与解决方案
- 评估结果与优化过程
- 技术选型与替代方案
- 项目亮点与个人贡献

---

# 10. 只需了解的扩展技术

以下技术不作为当前主线的深度学习目标，先理解定位、解决的问题和适用场景即可；只有项目或岗位需要时再深入。

- A2A（Agent-to-Agent）
- GraphRAG
- Tree of Thoughts
- LlamaIndex
- AutoGen
- CrewAI
- OpenAI Agents SDK
- Celery
- WebSocket
- `@langchain/react`（了解 `useStream` 的消息、工具调用、中断和线程状态，以及自定义传输适配器，见第 8.12 节）
- assistant-ui 等通用聊天 UI 方案
- OpenTelemetry 进阶
- Kubernetes 进阶
- LoRA
- vLLM
- Spring AI
- LangChain4j

---

# 11. 项目开发与学习进度记录

建议每完成一个主题，按以下格式记录，避免把“看过”误认为“掌握”或“实践完成”。

| 状态 | 含义 |
|---|---|
| 未开始 | 尚未学习 |
| 理论完成 | 已理解核心概念并形成笔记 |
| 代码实践中 | 正在实现或调试 |
| 实践完成 | 代码可运行，关键行为已验证 |
| 待复盘 | 已完成，但需要再次解释或补充实验 |

每个主题的记录建议包含：

- **知识点：** 本次覆盖的具体内容。
- **理解情况：** 能否用自己的话解释。
- **代码实践：** 对应代码、运行方式和结果。
- **验收结果：** 测试、截图或日志证据。
- **问题记录：** 遇到的问题与解决方式。
- **技术取舍：** 为什么采用当前方案，替代方案是什么。

---

# 12. 最终目标

最终形成一套完整的企业级 Agent 工程能力与项目成果：

1. 一套结构清晰、可维护的 Python 后端工程。
2. 一个具备真实售后业务能力的企业级 Agent。
3. 一套带权限过滤和评估能力的 RAG 系统。
4. 一套安全、可审计、支持人工审批的工具执行体系。
5. 一套支持持久化、恢复和实时事件推送的 Agent Run 系统。
6. 一个能够查看、追踪和回放 Agent 执行过程的控制台。
7. 一套可复现的测试、评估、部署和交付流程。
8. 一份能够支撑技术面试与项目讲述的完整技术文档。

**执行原则：实战按第 8 章的工程依赖推进。每个阶段用测试、截图或运行记录验收，并补充相应的学习笔记。**
