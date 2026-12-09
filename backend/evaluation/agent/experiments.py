"""可复现的优化实验：Prompt、模型与检索策略三类对比。

每个实验都固定其余变量，并把**实际使用的配置快照**写进报告：

- Prompt 实验：同一数据集、同一模型、同一检索参数，只换 Prompt 版本；
- 模型实验：同一数据集、同一 Prompt、同一检索参数，只换模型；
- 检索实验：同一数据集与 Prompt，只改 Top-K / score threshold，
  直接复用 ``evaluation.rag.runner`` 与 RAG 指标，不重复造轮子。

对比结果必须显式给出：数据集指纹是否一致、配置差异、指标分子分母、
哪些指标不可用。数据集不一致时只提示「不可直接比较」，不给出「提升」结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from evaluation.agent.prompts import PromptVariant, resolve_prompt
from evaluation.agent.report import DEFAULT_OUTPUT_DIR

# 比值型指标的统一结构。
_RATIO_KEYS = frozenset({"numerator", "denominator", "value"})


@dataclass(frozen=True)
class ExperimentConfig:
    """一次实验的配置快照（报告必须能看出实际用了什么）。"""

    experiment_name: str
    prompt_version: str
    model_name: str
    top_k: int
    score_threshold: float | None
    mode: str

    def snapshot(self) -> dict:
        return {
            "experiment_name": self.experiment_name,
            "prompt_version": self.prompt_version,
            "model_name": self.model_name,
            "top_k": self.top_k,
            "score_threshold": self.score_threshold,
            "mode": self.mode,
        }


def collect_ratio_metrics(summary: dict, prefix: str = "") -> dict[str, dict]:
    """递归收集报告里所有「分子/分母/比值」单元，得到可比较的路径表。"""

    collected: dict[str, dict] = {}
    for key, value in (summary or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            if _RATIO_KEYS <= set(value):
                collected[path] = value
            else:
                collected.update(collect_ratio_metrics(value, f"{path}."))
    return collected


def _dataset_info(report: dict) -> dict:
    meta = report.get("meta") or {}
    dataset = meta.get("dataset")
    if isinstance(dataset, dict):
        return {
            "version": dataset.get("version"),
            "hash": dataset.get("hash"),
            "cases": dataset.get("cases"),
            "path": dataset.get("path"),
        }
    # RAG 报告的元信息结构不同，按它的字段读取。
    return {
        "version": meta.get("dataset_version"),
        "hash": meta.get("dataset_hash"),
        "cases": (report.get("summary") or {}).get("counts", {}).get("cases"),
        "path": meta.get("dataset_path"),
    }


def _config_snapshot(report: dict) -> dict:
    meta = report.get("meta") or {}
    snapshot: dict[str, Any] = {}
    if "prompt" in meta or "model" in meta or "retrieval" in meta:
        snapshot["prompt"] = meta.get("prompt")
        snapshot["model"] = meta.get("model")
        snapshot["retrieval"] = meta.get("retrieval")
    else:
        snapshot["top_k"] = meta.get("top_k")
        snapshot["score_threshold"] = meta.get("score_threshold")
        snapshot["embedding_model"] = meta.get("embedding_model")
        snapshot["generation"] = meta.get("generation")
    snapshot["mode"] = (meta.get("execution") or {}).get("mode") or meta.get("mode")
    snapshot["real_model"] = (meta.get("execution") or {}).get(
        "real_model"
    ) if meta.get("execution") else meta.get("generation", {}).get("real_model")
    return snapshot


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            flat.update(_flatten(item, f"{prefix}{key}."))
    else:
        flat[prefix.rstrip(".")] = value
    return flat


def compare_reports(baseline: dict, candidate: dict) -> dict:
    """比较两次实验，输出指标变化、配置差异与可比性结论。"""

    baseline_dataset = _dataset_info(baseline)
    candidate_dataset = _dataset_info(candidate)
    hash_match = (
        baseline_dataset["hash"] is not None
        and baseline_dataset["hash"] == candidate_dataset["hash"]
    )

    baseline_config = _config_snapshot(baseline)
    candidate_config = _config_snapshot(candidate)
    flat_baseline = _flatten(baseline_config)
    flat_candidate = _flatten(candidate_config)
    changed: dict[str, dict] = {}
    for key in sorted(set(flat_baseline) | set(flat_candidate)):
        before = flat_baseline.get(key)
        after = flat_candidate.get(key)
        if before != after:
            changed[key] = {"baseline": before, "candidate": after}

    baseline_metrics = collect_ratio_metrics(baseline.get("summary") or {})
    candidate_metrics = collect_ratio_metrics(candidate.get("summary") or {})

    metrics: list[dict] = []
    unavailable: list[str] = []
    for path in sorted(set(baseline_metrics) | set(candidate_metrics)):
        before = baseline_metrics.get(path)
        after = candidate_metrics.get(path)
        before_value = before.get("value") if before else None
        after_value = after.get("value") if after else None
        delta = (
            round(after_value - before_value, 6)
            if before_value is not None and after_value is not None
            else None
        )
        if before_value is None or after_value is None:
            unavailable.append(path)
        metrics.append(
            {
                "path": path,
                "baseline": before,
                "candidate": after,
                "delta": delta,
            }
        )

    notes: list[str] = []
    if not hash_match:
        notes.append("两次实验的数据集指纹不一致，指标差异不能归因于配置变化")
    if not changed:
        notes.append("配置没有差异：这一次不是对比实验")
    baseline_mode = baseline_config.get("mode")
    candidate_mode = candidate_config.get("mode")
    if baseline_mode != candidate_mode:
        notes.append(f"执行模式不同（{baseline_mode} vs {candidate_mode}），结论不可直接比较")
    if not baseline_config.get("real_model") or not candidate_config.get("real_model"):
        notes.append("至少一侧不是真实模型，结果只能证明流程与指标计算，不能证明模型质量")
    if unavailable:
        notes.append("存在不可用指标（分子或分母为空），不可当作 0 参与结论")

    return {
        "comparable": hash_match and baseline_mode == candidate_mode,
        "dataset": {
            "baseline": baseline_dataset,
            "candidate": candidate_dataset,
            "hash_match": hash_match,
        },
        "config": {
            "baseline": baseline_config,
            "candidate": candidate_config,
            "changed": changed,
        },
        "metrics": metrics,
        "unavailable_metrics": unavailable,
        "notes": notes,
    }


def format_comparison(comparison: dict) -> str:
    """把对比结果渲染成命令行可读文本。"""

    lines = [
        f"数据集一致：{'是' if comparison['dataset']['hash_match'] else '否'}"
        f"（{comparison['dataset']['baseline']['version']} → "
        f"{comparison['dataset']['candidate']['version']}）",
        f"可直接比较：{'是' if comparison['comparable'] else '否'}",
        "配置差异：",
    ]
    changed = comparison["config"]["changed"]
    if not changed:
        lines.append("  （无）")
    for key, value in changed.items():
        lines.append(f"  {key}: {value['baseline']} → {value['candidate']}")
    lines.append("指标对比：")
    for item in comparison["metrics"]:
        before = item["baseline"]["value"] if item["baseline"] else None
        after = item["candidate"]["value"] if item["candidate"] else None
        delta = item["delta"]
        lines.append(
            f"  {item['path']}: "
            f"{'n/a' if before is None else f'{before:.4f}'} → "
            f"{'n/a' if after is None else f'{after:.4f}'}"
            + ("" if delta is None else f"（{delta:+.4f}）")
        )
    if comparison["notes"]:
        lines.append("结论限制：")
        lines.extend(f"  - {note}" for note in comparison["notes"])
    return "\n".join(lines)


async def run_prompt_experiment(
    *,
    baseline_prompt: PromptVariant,
    candidate_prompt: PromptVariant,
    experiment_prefix: str = "agent-prompt",
    **kwargs: Any,
) -> dict:
    """Prompt 对比：固定数据集、模型与检索参数，只换 Prompt 版本。"""

    from evaluation.agent.runner import run_evaluation

    baseline = await run_evaluation(
        **kwargs,
        prompt_variant=baseline_prompt,
        experiment_name=f"{experiment_prefix}:{baseline_prompt.name}",
    )
    candidate = await run_evaluation(
        **kwargs,
        prompt_variant=candidate_prompt,
        experiment_name=f"{experiment_prefix}:{candidate_prompt.name}",
    )
    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "prompt"
    comparison["baseline_report"] = baseline["meta"]["evaluation_run_id"]
    comparison["candidate_report"] = candidate["meta"]["evaluation_run_id"]
    return comparison


async def run_model_experiment(
    *,
    baseline_model_factory,
    baseline_model_name: str,
    candidate_model_factory,
    candidate_model_name: str,
    experiment_prefix: str = "agent-model",
    real_model: bool = False,
    **kwargs: Any,
) -> dict:
    """模型对比：固定数据集、Prompt 与检索参数，只换模型。"""

    from evaluation.agent.runner import run_evaluation

    baseline = await run_evaluation(
        **kwargs,
        model_factory=baseline_model_factory,
        model_name=baseline_model_name,
        real_model=real_model,
        experiment_name=f"{experiment_prefix}:{baseline_model_name}",
    )
    candidate = await run_evaluation(
        **kwargs,
        model_factory=candidate_model_factory,
        model_name=candidate_model_name,
        real_model=real_model,
        experiment_name=f"{experiment_prefix}:{candidate_model_name}",
    )
    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "model"
    comparison["baseline_report"] = baseline["meta"]["evaluation_run_id"]
    comparison["candidate_report"] = candidate["meta"]["evaluation_run_id"]
    return comparison


async def run_retrieval_experiment(
    *,
    tenant_id: UUID,
    user_id: UUID,
    baseline_top_k: int,
    candidate_top_k: int,
    baseline_threshold: float | None = None,
    candidate_threshold: float | None = None,
    dataset_path: str | None = None,
    output_dir: str = str(DEFAULT_OUTPUT_DIR),
    retrieval_only: bool = True,
    session_factory=None,
    experiment_prefix: str = "rag-retrieval",
) -> dict:
    """检索策略对比：复用 RAG 评估 Runner 与既有 RAG 指标。"""

    from evaluation.rag.runner import run_evaluation as run_rag_evaluation

    shared: dict[str, Any] = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "dataset_path": dataset_path,
        "output_dir": output_dir,
        "retrieval_only": retrieval_only,
    }
    if session_factory is not None:
        shared["session_factory"] = session_factory

    baseline = await run_rag_evaluation(
        **shared,
        top_k=baseline_top_k,
        score_threshold=baseline_threshold,
    )
    candidate = await run_rag_evaluation(
        **shared,
        top_k=candidate_top_k,
        score_threshold=candidate_threshold,
    )
    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "retrieval"
    comparison["baseline_report"] = baseline["meta"]["evaluation_run_id"]
    comparison["candidate_report"] = candidate["meta"]["evaluation_run_id"]
    comparison["experiment_prefix"] = experiment_prefix
    return comparison


__all__ = [
    "ExperimentConfig",
    "collect_ratio_metrics",
    "compare_reports",
    "format_comparison",
    "resolve_prompt",
    "run_model_experiment",
    "run_prompt_experiment",
    "run_retrieval_experiment",
]
