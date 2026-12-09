# 单 Agent / 多 Agent 复杂投诉评估报告

- 运行模式：真实模型评估
- run_id：`1beaacb2-e5bf-46f9-b560-8a1b0b2163cd`
- 时间（UTC）：2026-12-09T03:06:25.806528+00:00
- 数据集版本：`multi-agent-complaint-eval-1.0`（4 条合成样例）
- Prompt 版本：`8.18-v1`
- 研判协议版本：`1.0`
- 评估规则版本：`eval-rules-1.0`
- Agent 配置：Supervisor=`complaint_triage_supervisor`，Subagents=policy_subagent, logistics_subagent，写工具=不允许
- 工具配置：Policy=`search_after_sales_knowledge`，Logistics=`get_order_logistics`
- 模型：`deepseek-flash`
- Python：`3.14.8`
- Git commit：`81076bbab2dabf7e3e5ca63ec1bc02609be00651`
- MCP 地址：`http://127.0.0.1:8100/mcp`

## 指标口径

task_success = 流程完成（task_status=completed 且回答非空，多 Agent 还需研判状态为 succeeded/partial）且回答命中至少一个 must_mention_any 要点；要点命中不等于事实正确性。

成本为估算值：输入 2.0 / 百万 token，输出 8.0 / 百万 token（CNY），不代表供应商账单。

## 对比结果

| 指标 | 原单 Agent | Deep Agents + Subagents |
| --- | --- | --- |
| Task Success Rate | 100.0% | 100.0% |
| Pipeline Completion | 100.0% | 100.0% |
| Answer Signal Rate | 100.0% | 100.0% |
| Evidence Accuracy | N/A | 100.0% |
| Handoff Completeness | N/A | 97.9% |
| Failure Rate | 0.0% | 0.0% |
| Latency Mean / P50 (ms) | 12374.00 / 11882.50 | 71754.00 / 66771.50 |
| Total Tokens | 76499 | 145380 |
| Estimated Cost (CNY) | 0.199 | 0.419316 |
| Debug Artifacts (mean) | 8.00 | 8.50 |

## 失败明细

- 无。

## 说明与限制

- Evidence Accuracy 对单 Agent 流程记为 N/A：单 Agent 没有 Supervisor 证据交接；其知识库引用数量单独记录在个案结果中。
- Handoff Completeness 只对多 Agent 流程有意义。
- Answer Signal 只检查是否命中预登记要点，不是语义事实核验；不得据此宣称答案事实正确。
- Mock 模式不调用真实模型、数据库、知识库与 MCP，只验证流程与指标计算。
- 真实模式必须使用合成租户、合成订单与合成知识数据；报告中不写入回答原文、租户 ID、用户 ID 或引用正文。
