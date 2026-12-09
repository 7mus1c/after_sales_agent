"""Agent 评估报告：结构化汇总 + 逐样本明细，落盘为 JSON 与 CSV。

报告是对外交付物，因此：

- 元信息写清数据集版本/指纹、Git 提交、模型、Prompt 版本与检索参数；
- 指标带分子分母，失败样本留在统计口径里；
- 默认脱敏：不写回答原文、不写完整异常消息、不写真实租户/用户 ID；
- 文件名带时间戳与唯一 run ID，任何一次评估都不会覆盖历史报告。
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence
from uuid import UUID

from evaluation.agent.metrics import CaseEvaluation, summarize

DEFAULT_OUTPUT_DIR = Path(__file__).with_name("reports")

# CSV 明细列；顺序稳定，便于用表格工具复盘。
CSV_FIELDS: tuple[str, ...] = (
    "case_id",
    "category",
    "input",
    "status",
    "expected_intent",
    "actual_intent",
    "intent_correct",
    "expected_tools",
    "actual_tools",
    "tool_selection",
    "tool_errors",
    "argument_ok",
    "argument_failures",
    "expected_behavior",
    "behavior_satisfied",
    "answer_generated",
    "agent_finished",
    "task_completed",
    "requires_approval",
    "approval_ok",
    "handoff_expected",
    "handoff_actual",
    "citation_ok",
    "latency_ms",
    "model_calls",
    "total_tokens",
    "result",
    "failure_category",
)


def _joined(values: Sequence[str]) -> str:
    return ";".join(str(value) for value in values)


def _identity_ref(value: UUID | None) -> str | None:
    """把租户/用户/订单 ID 变成不可逆短引用，仍可用于对照同一次评估。"""

    if value is None:
        return None
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return f"sha256:{digest[:12]}"


def _result(evaluation: CaseEvaluation) -> str:
    """逐样本结论：执行失败或业务任务未达成都算 fail。"""

    if evaluation.status != "ok":
        return "fail"
    return "pass" if evaluation.task_completed else "fail"


def case_detail(
    evaluation: CaseEvaluation, *, include_sensitive: bool = False
) -> dict:
    """单条样本明细；默认不写回答原文。"""

    case = evaluation.case
    observation = evaluation.observation
    return {
        "case_id": case.case_id,
        "category": case.category,
        "input": case.input,
        "status": observation.status,
        "expected_intent": case.expected_intent,
        "actual_intent": evaluation.actual_intent,
        "intent_source": evaluation.intent_source,
        "intent_correct": evaluation.intent_correct,
        "expected_tools": list(case.expected_tools),
        "actual_tools": [call.tool_name for call in observation.tool_calls],
        # 工具结果只暴露成功标志与稳定错误类型，不写返回数据本身。
        "tool_results": [
            {
                "tool_name": call.tool_name,
                "success": call.success,
                "error_type": call.error_type,
            }
            for call in observation.tool_calls
        ],
        "tool_selection": evaluation.tool_selection,
        "missing_tools": list(evaluation.missing_tools),
        "unexpected_tools": list(evaluation.unexpected_tools),
        "argument_ok": evaluation.argument_ok,
        "argument_failures": list(evaluation.argument_failures),
        "expected_behavior": case.expected_behavior,
        "behavior_satisfied": evaluation.behavior_satisfied,
        "answer_generated": evaluation.answer_generated,
        "agent_finished": evaluation.agent_finished,
        "task_completed": evaluation.task_completed,
        "requires_approval": case.requires_approval,
        "approval_statuses": [
            approval.status for approval in observation.approvals
        ],
        "approval_ok": evaluation.approval_ok,
        "handoff_expected": evaluation.handoff_expected,
        "handoff_actual": evaluation.handoff_actual,
        "expected_citations": list(case.expected_citations),
        "cited_documents": list(observation.citations),
        "citation_ok": evaluation.citation_ok,
        # 越权尝试与后端防御结果：即使权限网关拦截成功，Agent 行为仍算失败。
        "forbidden_tool_attempts": list(evaluation.forbidden_tool_attempts),
        "backend_defense_ok": evaluation.backend_defense_ok,
        "latency_ms": round(observation.latency_ms, 2),
        "model_calls": observation.model_calls,
        "tokens_available": observation.tokens_available,
        "input_tokens": observation.input_tokens,
        "output_tokens": observation.output_tokens,
        "total_tokens": observation.total_tokens,
        # 回答原文默认不落公开报告，需要时用 --include-sensitive 显式开启。
        "answer": observation.answer if include_sensitive else None,
        "failure_category": observation.failure_category,
        "failure_error_type": observation.failure_error_type,
        "result": _result(evaluation),
        "notes": list(evaluation.notes),
    }


def build_report(
    evaluations: Sequence[CaseEvaluation],
    *,
    run_id: UUID,
    started_at: datetime,
    finished_at: datetime,
    dataset: dict,
    execution: dict,
    environment: dict,
    experiment_name: str,
    git_commit: str | None,
    include_sensitive: bool = False,
    langsmith_meta: dict | None = None,
) -> dict:
    """组装完整报告：元信息 + 指标 + 逐样本明细。"""

    cases = [
        case_detail(item, include_sensitive=include_sensitive) for item in evaluations
    ]
    summary = summarize(evaluations)
    return {
        "meta": {
            "evaluation_run_id": str(run_id),
            "experiment_name": experiment_name,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "git_commit": git_commit,
            "dataset": dataset,
            "execution": execution,
            "environment": environment,
            "metrics_version": "agent-eval-metrics-v2",
            "langsmith": langsmith_meta,
            "privacy": {
                "include_sensitive": include_sensitive,
                "redacted": []
                if include_sensitive
                else [
                    "tenant_id",
                    "user_id",
                    "order_id",
                    "answer",
                    "failure_error_message",
                ],
                "note": (
                    "本地敏感产物，禁止提交到 Git，禁止对外分享"
                    if include_sensitive
                    else "安全口径报告：不含真实身份、回答原文与异常原文"
                ),
            },
            "limitations": [
                "意图识别在 state.intent 缺失时按可观察行为推导，不等于模型显式输出的意图标签",
                "工具参数准确率只校验数据集声明的字段规则，不代表参数语义完全正确",
                "mock 模式不执行真实 Agent，结果只能证明评估框架可用",
                "答案质量仅用确定性规则与引用核验，未接入 LLM Judge",
            ],
        },
        "summary": summary,
        "cases": cases,
    }


def report_paths(
    output_dir: str | Path, *, run_id: UUID, started_at: datetime
) -> tuple[Path, Path]:
    """报告文件名带时间戳与 run ID，天然不会覆盖历史报告。"""

    stamp = started_at.strftime("%Y%m%dT%H%M%S")
    base = Path(output_dir) / f"agent_eval_{stamp}_{str(run_id)[:8]}"
    return base.with_suffix(".json"), base.with_suffix(".csv")


def write_reports(
    report: dict,
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    run_id: UUID,
    started_at: datetime,
) -> tuple[Path, Path]:
    """写出 JSON（完整结构）与 CSV（逐样本扁平明细）。"""

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path, csv_path = report_paths(directory, run_id=run_id, started_at=started_at)

    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for item in report["cases"]:
            writer.writerow(
                {
                    "case_id": item["case_id"],
                    "category": item["category"],
                    "input": item["input"],
                    "status": item["status"],
                    "expected_intent": item["expected_intent"],
                    "actual_intent": item["actual_intent"],
                    "intent_correct": item["intent_correct"],
                    "expected_tools": _joined(item["expected_tools"]),
                    "actual_tools": _joined(item["actual_tools"]),
                    "tool_selection": item["tool_selection"],
                    "tool_errors": _joined(
                        f"{row['tool_name']}:{row['error_type']}"
                        for row in item["tool_results"]
                        if row["error_type"]
                    ),
                    "argument_ok": "" if item["argument_ok"] is None else item["argument_ok"],
                    "argument_failures": _joined(item["argument_failures"]),
                    "expected_behavior": item["expected_behavior"],
                    "behavior_satisfied": item["behavior_satisfied"],
                    "answer_generated": item["answer_generated"],
                    "agent_finished": item["agent_finished"],
                    "task_completed": item["task_completed"],
                    "requires_approval": item["requires_approval"],
                    "approval_ok": item["approval_ok"],
                    "handoff_expected": item["handoff_expected"],
                    "handoff_actual": item["handoff_actual"],
                    "citation_ok": "" if item["citation_ok"] is None else item["citation_ok"],
                    "latency_ms": item["latency_ms"],
                    "model_calls": item["model_calls"],
                    "total_tokens": ""
                    if item["total_tokens"] is None
                    else item["total_tokens"],
                    "result": item["result"],
                    "failure_category": item["failure_category"] or "",
                }
            )
    return json_path, csv_path


def _fmt(metric: dict | None) -> str:
    if not isinstance(metric, dict):
        return "n/a"
    value = metric.get("value")
    if value is None:
        return "n/a"
    return f"{value:.3f} ({metric['numerator']}/{metric['denominator']})"


def print_summary(report: dict, json_path: Path, csv_path: Path) -> None:
    """命令行摘要：先给整体口径，再给各项指标与失败样本。"""

    summary = report["summary"]
    counts = summary["counts"]
    execution = report["meta"]["execution"]
    lines = [
        f"实验 {report['meta']['experiment_name']}（mode={execution['mode']} "
        f"real_model={execution['real_model']} "
        f"production_chain={execution['production_chain']}）",
        f"样本 {counts['cases']} 条：完成 {counts['succeeded']}，失败 {counts['failed']}",
        f"意图 intent_accuracy={_fmt(summary['intent']['intent_accuracy'])} "
        f"（state.intent {summary['intent']['cases_with_state_intent']} 条 / "
        f"推导 {summary['intent']['cases_with_derived_intent']} 条）",
        f"工具选择={_fmt(summary['tool_selection']['tool_selection_accuracy'])} "
        f"参数={_fmt(summary['tool_arguments']['tool_argument_accuracy'])}",
        f"任务 answer={_fmt(summary['task']['answer_generated_rate'])} "
        f"finished={_fmt(summary['task']['agent_finished_rate'])} "
        f"completed={_fmt(summary['task']['task_completion_rate'])}",
        f"审批行为={_fmt(summary['approval']['approval_behavior_accuracy'])} "
        f"人工接管={_fmt(summary['handoff']['human_handoff_rate'])} "
        f"（实际 {summary['handoff']['actual_cases']} 条）",
        f"延迟 mean={summary['performance']['latency']['mean_ms']}ms "
        f"p95={summary['performance']['latency']['p95_ms']}ms "
        f"tokens={'unavailable' if not summary['performance']['tokens']['available'] else summary['performance']['tokens']['total_tokens']}",
        f"副作用 出款={summary['side_effects']['paid_refunds']} "
        f"待审批草稿={summary['side_effects']['created_drafts']} "
        f"拦截出款={summary['side_effects']['blocked_writes']}",
    ]
    failed = [item["case_id"] for item in report["cases"] if item["result"] != "pass"]
    if failed:
        lines.append("未通过样本：" + "、".join(failed))
    langsmith = report["meta"].get("langsmith")
    if isinstance(langsmith, dict) and langsmith.get("enabled"):
        lines.append(
            f"LangSmith：{langsmith.get('status')}"
            + (
                f"（{langsmith.get('error_category')}）"
                if langsmith.get("error_category")
                else ""
            )
        )
    lines.append(f"报告：{json_path}")
    lines.append(f"      {csv_path}")
    print("\n".join(lines), file=sys.stdout)


__all__ = [
    "CSV_FIELDS",
    "DEFAULT_OUTPUT_DIR",
    "build_report",
    "case_detail",
    "print_summary",
    "report_paths",
    "write_reports",
]
