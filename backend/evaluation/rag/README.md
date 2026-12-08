# RAG 评测体系（第一版基准集）

本目录是售后 Agent 知识库问答的可复现评测入口。评测只读取生产链路的事实输出，不改写任何业务行为。

## 目录

| 文件 | 职责 |
| --- | --- |
| `dataset.csv` | 18 条正式基准样本（Q001–Q018），原始标注原样保存 |
| `dataset.py` | CSV 加载、字段校验、多值拆分、无证据规范化 |
| `metrics.py` | 检索/生成/引用/性能指标与逐样本判定口径 |
| `generation.py` | 生产答案生成链路适配器（`run_ticket_agent`） |
| `runner.py` | 统一执行入口与 CLI |
| `report.py` | `report.json` 与 `report.csv` 生成 |
| `reports/` | 评测报告输出目录（每次运行一个文件，不覆盖） |

## 执行方法

```bash
cd backend

# 只跑检索与引用（不需要真实 LLM）
python -m evaluation.rag.runner \
  --tenant-id <UUID> --user-id <UUID> --retrieval-only

# 完整 RAG 评测：真实检索 + 真实 DeepSeek 生成 + 真实引用
python -m evaluation.rag.runner \
  --tenant-id <UUID> --user-id <UUID> --top-k 5
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--tenant-id` / `--user-id` | 必填；必须同租户且具备 `knowledge:read` |
| `--top-k` | 检索 Top-K，缺省取 `KNOWLEDGE_TOP_K_DEFAULT` |
| `--score-threshold` | 相似度阈值，缺省取 `KNOWLEDGE_SCORE_THRESHOLD` |
| `--dataset` | 数据集路径，缺省 `dataset.csv` |
| `--retrieval-only` | 只跑检索与引用，不调用生成 |
| `--output-dir` | 报告目录，缺省 `reports/` |

退出码：`0` 全部样本成功；`1` 存在失败样本；`2` 数据集校验失败；`3` 权限不足。

## 评测链路

1. 加载并校验 `dataset.csv`（18 条、字段齐全、ID 唯一、枚举合法）；
2. 检查租户/用户 `knowledge:read` 权限，权限不足直接终止；
3. 每条问题调用真实 `knowledge_retrieval_service.search()`；
4. 需要时调用生产生成入口 `run_ticket_agent()`（与 `POST /agent/chat` 同一条链路），
   答案由 `extract_agent_response()` 提取，引用取自 `TicketAgentContext.knowledge_citations`；
5. 引用再按数据库当前授权状态复核，越权/失效引用计入 `invalid_citation_rate`；
6. 计算四组指标并写出报告。

## 指标口径（确定性规则判定器）

先明确判定器身份：本目录用的是**确定性规则判定器**，不是通用语义事实验证器。
它只检查已登记的必要条件、数值断言与禁止性断言，规则之外的事实错误检测不到。

- 检索：`recall@1/3/5`、`precision@k`、`mrr`、`evidence_document_hit_rate`；
  多文档样本按「期望文档集合」计算，不是只判断第一份文档。
- 生成：`rule_based_answer_pass_rate`（**已登记规则下的通过率**，覆盖全部成功样本）、
  `fact_correctness`（只在登记了事实规则的样本上统计，必须拒答样本不进这个分母）、
  `condition_completeness`（必要条件分组覆盖）、`evidence_faithfulness`（引用片段对
  必要条件的支撑度）、`abstention_accuracy`、`unsupported_claim_rate`、`over_promise_rate`。
  判定前统一数字写法与标点，否定词按小句（含后置否定）判断，避免「7 日内 / 七日内」
  「24 小时内到账没有依据」这类误判；数值核验只在对应断言语境里生效——复述题干的时点
  （「签收第十个月」）、相邻条款（「配件 3 个月」）、别的流程（「一个工作日内登记」）
  都不算矛盾。
- `unsupported_claim_rate` 的口径是 `registered_forbidden_claims_only`：**只统计已登记的
  禁止性断言**，不是通用的「无依据断言」检测，不能据此宣称覆盖了所有无依据陈述。
- 引用：`citation_presence`、`citation_document_accuracy`、`citation_coverage`、
  `citation_faithfulness`、`invalid_citation_rate`。
- 性能：`retrieval_latency`、`generation_latency`、`total_latency` 的 mean/p50/p95。

所有指标输出 `numerator`/`denominator`/`value`，没有分母时 `value` 为 `null`，不写 0 充数。

规则覆盖与人审语义：

- 每条样本在报告 `cases[].rule_coverage` 里给出 `required_rules` / `numeric_rules` /
  `forbidden_rules` / `human_reviewed`，汇总在 `summary.rule_coverage`。
- `needs_review` 只由「是否已有完整人工审核结论」决定：登记了 `must_avoid` 或数值断言
  只代表做了局部矛盾核验，**不等于语义已被核验**。首次接入的基准集没有人工审核结论，
  因此 18 条全部标记需要复核。
- 没有 LLM Judge 时报告固定写 `semantic_judge_enabled=false`（`meta` 与
  `summary.generation` / `summary.rule_coverage` 都有），不得宣称完成了语义验证。

阶段成功率与端到端统计：

- `retrieval.success_rate`、`generation.success_rate`、`end_to_end.success_rate`、`end_to_end.correct_rate`；
- 质量指标只覆盖成功样本（`quality_scope=quality_on_successful_generations`），
  端到端正确率的分母永远是全部 18 条，失败样本不会被剔除也不会被算成正确；
- 只跑检索时生成阶段的分母为 0、值为 `null`，不虚构生成成功率。

口径补充：

- 文档标题匹配忽略空白、大小写与扩展名：标注写 `01_退换货政策.pdf`，库里 title 常是
  `01_退换货政策`，两者视为同一文档；明细里展示真实检索到的标题。
- 引用指标的分母是「需要证据且检索有候选」的样本，无答案样本不进这个分母。
- 「无答案样本」按 `expected_behavior=必须拒答/说明无依据` 统计，检索有候选不算错，
  只看最终是否拒答、是否把无关候选当证据引用。
- 只跑检索时 `generation` 为 `null`，引用来自 `resolve_citations()` 的复核结果，
  生成耗时统计的 `count` 为 0。

## 报告

每次运行输出两个文件：

- `reports/rag_eval_<时间戳>_<run_id>.json`：元信息 + 四组指标 + 逐样本明细；
- `reports/rag_eval_<时间戳>_<run_id>.csv`：逐样本扁平明细，UTF-8（带 BOM 便于 Excel 打开）。

口径补充：

- 文档标题匹配忽略空白、大小写与扩展名：标注写 `01_退换货政策.pdf`，库里 title 常是
  `01_退换货政策`，两者视为同一文档；明细里展示真实检索到的标题。
- 引用指标的分母是「需要证据且检索有候选」的样本，无答案样本不进这个分母。
- 「无答案样本」按 `expected_behavior=必须拒答/说明无依据` 统计，检索有候选不算错，
  只看最终是否拒答、是否把无关候选当证据引用。
- 只跑检索时 `generation` 为 `null`，引用来自 `resolve_citations()` 的复核结果，
  生成耗时统计的 `count` 为 0。

元信息包含 `evaluation_run_id`、起止时间、`dataset_version`/`dataset_hash`、租户、用户、
`embedding_model`、`meta.generation.model`、`top_k`、`score_threshold`、chunk 配置、
`semantic_judge_enabled`、judge（本轮为 `null`）与 Git 提交号。**Fake LLM 运行时
`real_model=false`**，不得据此声称真实生成质量已达标。

失败样本的写法：`failure_category` 写稳定分类（`retrieval_failed` / `generation_failed` /
`citation_failed`），`failure_error_type` 写异常类型（如 `RuntimeError`），
`failure_reason` 默认不写（JSON 为 `null`、CSV 为空串）。完整异常消息可能带 UUID、
数据库地址、密钥或用户原话，只允许出现在终端日志与 `--include-sensitive` 的本地报告里。

## 报告敏感性与分享规则

- 默认（安全口径）报告**不含**：真实 `tenant_id` / `user_id`（改用 `sha256:` 短引用）、
  模型答案原文、引用片段、内部 chunk id、**完整异常消息**；保留 `question_id`、指标、
  分数、耗时与失败分类。
- 本地排查需要答案原文或异常原文时显式加 `--include-sensitive`，产物会被标记为本地
  敏感文件，`meta.privacy.include_sensitive=true`，**禁止提交 Git、禁止对外分享**。
- `reports/` 下的 `*.json` / `*.csv` 已写入 `.gitignore`，只有 `reports/README.md` 入库；
  历史报告不会被新运行覆盖（文件名带时间戳与 run_id）。
- 评测期间进程内禁用业务写操作（工单、退款、换货、投诉），拦截次数记在
  `meta.generation.business_writes_blocked`，保证评测不会在业务库留下单据。

## 业务写保护的使用前提

写保护采用**进程内 monkeypatch**：把 `BLOCKED_WRITES` 登记的服务函数临时替换为抛
`BusinessWriteBlockedError` 的版本，退出上下文后还原（中途异常也还原）。

- 任何登记的模块或函数不存在时立即抛 `WriteProtectionConfigError` 并终止评测，
  **不会静默跳过**——跳过等于把某个写入口留在开启状态。
- 因此评测必须用独立 CLI 进程运行（`python -m evaluation.rag.runner`），不要在同进程里
  与其它业务请求并发执行；业务进程不受该保护影响。

## 诚实性约定

- 生成质量只认真实生成结果；Fake LLM 只能用于验证评测逻辑，报告里
  `meta.generation.real_model=false` 会明确标注，不得据此声称真实生成质量已达标。
- LLM Judge 本轮未启用，`meta.judge` 为 `null`；确定性规则作为基础门禁。
- 单条样本异常会以 `retrieval_failed` / `generation_failed` / `citation_failed`
  记入报告，CLI 返回非 0，不会出现「跳过失败仍宣称全部成功」。
