"""把评估结果渲染为 Markdown；只包含聚合指标，不输出回答原文。"""

from __future__ import annotations


def _percent(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.1f}%"


def _number(value: float | None, digits: int = 2) -> str:
    return "N/A" if value is None else f"{value:.{digits}f}"


def _flow_row(summaries: list[dict], flow: str) -> dict | None:
    return next((item for item in summaries if item["flow"] == flow), None)


def render_markdown(report: dict) -> str:
    env = report["environment"]
    dataset = report["dataset"]
    cost = report["cost_model"]
    summaries = report["summaries"]
    single = _flow_row(summaries, "single")
    multi = _flow_row(summaries, "multi")

    mode_label = (
        "Mock（仅结构验证，不代表真实模型质量）"
        if report["mode"] == "mock"
        else "真实模型评估"
    )
    lines: list[str] = [
        "# 单 Agent / 多 Agent 复杂投诉评估报告",
        "",
        f"- 运行模式：{mode_label}",
        f"- run_id：`{report['run_id']}`",
        f"- 时间（UTC）：{report['created_at']}",
        f"- 数据集版本：`{dataset['dataset_version']}`（{dataset['case_count']} 条合成样例）",
        f"- Prompt 版本：`{env['prompt_version']}`",
        f"- 研判协议版本：`{env['protocol_version']}`",
        f"- 评估规则版本：`{env['evaluation_rules_version']}`",
        f"- Agent 配置：Supervisor=`{env['agent_config']['supervisor']}`，"
        f"Subagents={', '.join(env['agent_config']['subagents'])}，"
        f"写工具=不允许",
        f"- 工具配置：Policy=`{env['tool_config']['policy_tool']}`，"
        f"Logistics=`{env['tool_config']['logistics_tool']}`",
        f"- 模型：`{env['chat_model']}`",
        f"- Python：`{env['python']}`",
        f"- Git commit：`{env['git_commit'] or 'unknown'}`",
        f"- MCP 地址：`{env['mcp_url']}`",
        "",
        "## 指标口径",
        "",
        report["success_rule"],
        "",
        "成本为估算值：输入 "
        f"{cost['input_per_million_tokens']} / 百万 token，输出 "
        f"{cost['output_per_million_tokens']} / 百万 token（{cost['currency']}），"
        "不代表供应商账单。",
        "",
        "## 对比结果",
        "",
        "| 指标 | 原单 Agent | Deep Agents + Subagents |",
        "| --- | --- | --- |",
    ]

    def rate(summary: dict | None, key: str) -> str:
        if summary is None:
            return "N/A"
        if report["mode"] == "mock" and key == "task_success":
            # Mock 没有真实回答，语义成功率的分子没有意义。
            return "N/A (mock)"
        cases = summary["cases"] or 1
        return _percent(summary[key] / cases)

    lines.extend(
        [
            f"| Task Success Rate | {rate(single, 'task_success')} | {rate(multi, 'task_success')} |",
            f"| Pipeline Completion | {rate(single, 'completed')} | {rate(multi, 'completed')} |",
            f"| Answer Signal Rate | {rate(single, 'answer_signal')} | {rate(multi, 'answer_signal')} |",            "| Evidence Accuracy | "
            + _percent(single["evidence_accuracy"] if single else None)
            + " | "
            + _percent(multi["evidence_accuracy"] if multi else None)
            + " |",
            "| Handoff Completeness | "
            + _percent(single["handoff_completeness"] if single else None)
            + " | "
            + _percent(multi["handoff_completeness"] if multi else None)
            + " |",
            f"| Failure Rate | {_percent(single['failure_rate'] if single else None)} | "
            f"{_percent(multi['failure_rate'] if multi else None)} |",
            "| Latency Mean / P50 (ms) | "
            + _number(single["latency_mean_ms"] if single else None)
            + " / "
            + _number(single["latency_p50_ms"] if single else None)
            + " | "
            + _number(multi["latency_mean_ms"] if multi else None)
            + " / "
            + _number(multi["latency_p50_ms"] if multi else None)
            + " |",
            f"| Total Tokens | {single['total_tokens'] if single else 'N/A'} | "
            f"{multi['total_tokens'] if multi else 'N/A'} |",
            f"| Estimated Cost ({cost['currency']}) | "
            f"{single['estimated_cost'] if single else 'N/A'} | "
            f"{multi['estimated_cost'] if multi else 'N/A'} |",
            "| Debug Artifacts (mean) | "
            + _number(single["debug_artifacts_mean"] if single else None)
            + " | "
            + _number(multi["debug_artifacts_mean"] if multi else None)
            + " |",
            "",
        ]
    )

    lines.extend(
        [
            "## 失败明细",
            "",
        ]
    )
    any_failure = False
    for summary in summaries:
        if summary["failures"]:
            any_failure = True
            lines.append(
                f"- {summary['flow']}：{', '.join(summary['failures'])}"
            )
    if not any_failure:
        lines.append("- 无。")
    lines.append("")

    lines.extend(
        [
            "## 说明与限制",
            "",
            "- Evidence Accuracy 对单 Agent 流程记为 N/A：单 Agent 没有 Supervisor "
            "证据交接；其知识库引用数量单独记录在个案结果中。",
            "- Handoff Completeness 只对多 Agent 流程有意义。",
            "- Answer Signal 只检查是否命中预登记要点，不是语义事实核验；"
            "不得据此宣称答案事实正确。",
            "- Mock 模式不调用真实模型、数据库、知识库与 MCP，只验证流程与指标计算。",
            "- 真实模式必须使用合成租户、合成订单与合成知识数据；报告中不写入"
            "回答原文、租户 ID、用户 ID 或引用正文。",
            "",
        ]
    )
    return "\n".join(lines)
