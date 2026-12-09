# 单 Agent / 多 Agent 复杂投诉评估

本目录只评估 **8.18 复杂投诉研判** 的效果与工程代价，不评估 RAG 检索质量
（RAG 评估见 `backend/evaluation/rag/`）。

## 固定样例

- 数据集版本：`multi-agent-complaint-eval-1.0`（`dataset.py`）
- 全部为合成投诉文本，不含真实客户信息
- 样例通过 `--order-id` 注入合成订单 UUID
- 修改样例必须提升 `DATASET_VERSION`，旧报告不得与新口径直接比较

## 运行方式

```bash
cd backend

# 1) Mock：不调用真实模型 / 数据库 / 知识库 / MCP，只验证流程与指标计算
.venv/bin/python -m evaluation.multi_agent.runner --mode mock --flow both

# 2) 真实模型：必须显式确认，并使用隔离的合成租户/订单
.venv/bin/python -m evaluation.multi_agent.runner \
    --mode real --flow both --allow-real-model \
    --tenant-id <SYNTHETIC_TENANT_UUID> \
    --user-id <SYNTHETIC_USER_UUID> \
    --order-id <SYNTHETIC_ORDER_UUID>
```

真实模式要求：

- 已配置真实模型凭证；
- 已启动独立 MCP 物流服务（`python -m app.mcp` 或 `make dev`）；
- 使用隔离测试租户与合成订单，避免真实业务副作用；
- 复杂投诉研判全程只读，不会退款/换货/升级投诉。

`--write-report` 写出 `REPORT.md`；`--json-out` 把聚合 JSON 写入
`reports/`（该目录被 `.gitignore` 忽略）。

## 指标口径

| 指标 | 定义 |
| --- | --- |
| Task Success Rate | 流程完成（`task_status=completed` 且回答非空；多 Agent 还需研判状态为 `succeeded/partial`）**且**回答命中至少一个 `must_mention_any` 要点 |
| Pipeline Completion | 仅看流程是否完成，不看回答内容 |
| Answer Signal Rate | 回答是否命中预登记要点的比例 |
| Evidence Accuracy | 多 Agent：通过服务端校验的证据 /（通过+被拒绝）；单 Agent 不适用（N/A） |
| Handoff Completeness | 多 Agent 交接字段完整度（task_id/agent_name/status/conclusion/source + 证据或失败原因） |
| Failure Rate | 抛出异常或流程未完成的比例 |
| Latency | 单条样例墙钟耗时，报告 mean 与 p50 |
| Token Usage | 模型 `usage_metadata` 的输入/输出 token 汇总；缺失记 0，不做估算 |
| Estimated Cost | 按可配置单价估算，**不是供应商账单** |
| Debuggability | 可观察工件数量（消息数 + 多 Agent 交接数）的均值，不是严格质量分 |

重要限制：

- `must_mention_any` 只是「答案信号」，不是事实正确性判定；
- 单 Agent 没有 Supervisor 证据交接，Evidence Accuracy 记 N/A；
- Mock 模式的 Task Success 记 `N/A (mock)`，只用于验证流程可运行；
- 不得把 Mock 结果与真实模型结果混在同一结论中；
- 报告中不写入回答原文、租户 ID、用户 ID 或引用正文。

## 报告

- `REPORT.md`：最近一次运行生成的 Markdown 报告（包含运行环境、模型、Prompt 版本、
  数据集版本、指标与失败明细）；
- `reports/*.json`：本地聚合结果，默认不进入 Git。
