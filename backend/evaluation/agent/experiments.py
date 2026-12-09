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

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from app.db.session import AsyncSessionLocal
from app.services import order_service

from evaluation.agent.prompts import PromptVariant, resolve_prompt
from evaluation.agent.report import DEFAULT_OUTPUT_DIR
from evaluation.agent.safety import verify_evaluation_identity

# 比值型指标的统一结构。
_RATIO_KEYS = frozenset({"numerator", "denominator", "value"})

# 检索实验固定使用的 RAG 指标口径版本（RAG 报告当前未自带该字段）。
RAG_METRICS_VERSION = "rag-eval-v1"

# 实验分支的合成订单规格：两侧完全一致，保证初始业务状态等价。
DEFAULT_ORDER_SPEC: dict[str, Any] = {
    "product_id": "p-eval",
    "sku": "SKU-EVAL",
    "name": "合成评估商品",
    "quantity": 1,
    "unit_price": "100.00",
}


class ExperimentExecutionError(RuntimeError):
    """对比实验执行失败；携带两侧业务数据隔离信息，便于事后审计。"""

    def __init__(self, message: str, isolation: dict | None = None) -> None:
        super().__init__(message)
        self.isolation = isolation or {}


@dataclass(frozen=True)
class BranchIsolation:
    """一个实验分支持有的业务数据隔离信息。"""

    branch: str
    order_id: str | None
    order_no: str | None
    snapshot: dict
    fingerprint: str
    # database：真实落库的合成订单；scripted：mock 模式不写业务数据。
    source: str

    def as_dict(self) -> dict:
        return {
            "branch": self.branch,
            "order_id": self.order_id,
            "order_no": self.order_no,
            "snapshot": self.snapshot,
            "fingerprint": self.fingerprint,
            "source": self.source,
        }


def _fingerprint(snapshot: dict) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _snapshot(
    *, status: Any, total_amount: Any, refunded_amount: Any, items: list
) -> dict:
    """订单初始业务状态快照：只取与评估相关的稳定字段。"""

    return {
        "status": str(status),
        "total_amount": str(total_amount),
        "refunded_amount": str(refunded_amount),
        "item_count": len(items),
        "items": [
            {
                "sku": item.sku,
                "quantity": item.quantity,
                "unit_price": str(item.unit_price),
            }
            for item in items
        ],
    }


def scripted_branch_isolation(
    *,
    experiment: str,
    branch: str,
    spec: dict[str, Any] | None = None,
) -> BranchIsolation:
    """mock 模式的隔离声明：不写业务数据，两侧快照来自同一份合成规格。"""

    active = dict(spec or DEFAULT_ORDER_SPEC)
    quantity = int(active["quantity"])
    unit_price = str(active["unit_price"])
    snapshot = {
        "status": "paid",
        "total_amount": str(Decimal(unit_price) * quantity),
        "refunded_amount": "0",
        "item_count": 1,
        "items": [
            {"sku": str(active["sku"]), "quantity": quantity, "unit_price": unit_price}
        ],
    }
    return BranchIsolation(
        branch=branch,
        order_id=None,
        order_no=f"SYNTHETIC-{experiment}-{branch}",
        snapshot=snapshot,
        fingerprint=_fingerprint(snapshot),
        source="scripted",
    )


async def create_branch_order(
    *,
    session_factory,
    tenant_id: UUID,
    user_id: UUID,
    experiment: str,
    branch: str,
    spec: dict[str, Any] | None = None,
) -> BranchIsolation:
    """为一个实验分支创建独立合成订单。

    订单真实落库并归属指定合成租户/用户，order_no 带 ``EVAL-`` 标识，
    满足环境准入校验；不是随机 UUID 占位。
    """

    active = dict(spec or DEFAULT_ORDER_SPEC)
    order_no = f"EVAL-{experiment}-{branch}-{uuid4().hex[:8]}"
    async with session_factory() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[dict(active)],
        )
        items = await order_service.list_order_items(db, order.id)
        snapshot = _snapshot(
            status=order.status,
            total_amount=order.total_amount,
            refunded_amount=order.refunded_amount,
            items=items,
        )
        order_id = order.id
    return BranchIsolation(
        branch=branch,
        order_id=str(order_id),
        order_no=order_no,
        snapshot=snapshot,
        fingerprint=_fingerprint(snapshot),
        source="database",
    )


def assert_initial_state_equal(
    baseline: BranchIsolation, candidate: BranchIsolation
) -> None:
    """两侧初始业务状态必须等价，否则指标差异无法归因于配置变化。"""

    if baseline.fingerprint != candidate.fingerprint:
        raise ExperimentExecutionError(
            "实验两侧初始业务状态不一致，指标差异不能归因于配置变化",
            {
                "baseline": baseline.as_dict(),
                "candidate": candidate.as_dict(),
                "equivalent": False,
            },
        )


async def _prepare_isolation(
    *,
    experiment: str,
    mode: str,
    tenant_id: UUID | None,
    user_id: UUID | None,
    session_factory,
    spec: dict[str, Any] | None,
) -> tuple[BranchIsolation, BranchIsolation, dict]:
    """为两个分支准备独立且初始状态等价的业务数据。"""

    if mode == "real":
        if tenant_id is None or user_id is None or session_factory is None:
            raise ExperimentExecutionError(
                "真实对比实验必须提供合成租户、合成用户与 Session 工厂"
            )
        # 先确认库名/租户/用户，再创建合成订单：绝不在真实库里先造数据再失败。
        async with session_factory() as db:
            await verify_evaluation_identity(
                db, tenant_id=tenant_id, user_id=user_id, mode=mode
            )
        baseline = await create_branch_order(
            session_factory=session_factory,
            tenant_id=tenant_id,
            user_id=user_id,
            experiment=experiment,
            branch="baseline",
            spec=spec,
        )
        candidate = await create_branch_order(
            session_factory=session_factory,
            tenant_id=tenant_id,
            user_id=user_id,
            experiment=experiment,
            branch="candidate",
            spec=spec,
        )
    else:
        baseline = scripted_branch_isolation(
            experiment=experiment, branch="baseline", spec=spec
        )
        candidate = scripted_branch_isolation(
            experiment=experiment, branch="candidate", spec=spec
        )

    assert_initial_state_equal(baseline, candidate)
    isolation = {
        "experiment": experiment,
        "source": baseline.source,
        "equivalent": True,
        "branches": {
            "baseline": baseline.as_dict(),
            "candidate": candidate.as_dict(),
        },
        "note": (
            "两侧各自持有独立合成订单，初始快照一致；"
            "实验结束不删除订单、审批与退款记录，保留完整审计链"
        ),
    }
    return baseline, candidate, isolation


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


def _metrics_version(report: dict) -> str | None:
    """读取报告的指标口径版本；缺失或空值视为「不可比较」。"""

    meta = report.get("meta") or {}
    version = meta.get("metrics_version")
    if isinstance(version, str) and version.strip():
        return version.strip()
    return None


def compare_reports(baseline: dict, candidate: dict) -> dict:
    """比较两次实验，输出指标变化、配置差异与可比性结论。"""

    baseline_dataset = _dataset_info(baseline)
    candidate_dataset = _dataset_info(candidate)
    hash_match = (
        baseline_dataset["hash"] is not None
        and baseline_dataset["hash"] == candidate_dataset["hash"]
    )

    baseline_metrics_version = _metrics_version(baseline)
    candidate_metrics_version = _metrics_version(candidate)
    # 指标口径不同（或缺失）时，delta 没有业务含义，不能宣称提升。
    metrics_version_match = (
        baseline_metrics_version is not None
        and baseline_metrics_version == candidate_metrics_version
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
    if baseline_metrics_version is None or candidate_metrics_version is None:
        notes.append(
            "至少一侧缺少 metrics_version，指标口径未知，不得直接比较："
            f"{baseline_metrics_version} vs {candidate_metrics_version}"
        )
    elif not metrics_version_match:
        notes.append(
            "指标版本不一致（"
            f"{baseline_metrics_version} vs {candidate_metrics_version}）"
            "，分子分母口径可能不同，不得据此得出指标提升结论"
        )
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
        "comparable": (
            hash_match
            and baseline_mode == candidate_mode
            and metrics_version_match
        ),
        "dataset": {
            "baseline": baseline_dataset,
            "candidate": candidate_dataset,
            "hash_match": hash_match,
        },
        "metrics_version": {
            "baseline": baseline_metrics_version,
            "candidate": candidate_metrics_version,
            "match": metrics_version_match,
        },
        "metrics_version_match": metrics_version_match,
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

    metrics_version = comparison.get("metrics_version") or {}
    lines = [
        f"数据集一致：{'是' if comparison['dataset']['hash_match'] else '否'}"
        f"（{comparison['dataset']['baseline']['version']} → "
        f"{comparison['dataset']['candidate']['version']}）",
        f"指标版本一致：{'是' if comparison.get('metrics_version_match') else '否'}"
        f"（{metrics_version.get('baseline')} → {metrics_version.get('candidate')}）",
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


def _strip_shared_identity(kwargs: dict[str, Any]) -> None:
    """实验自己管理订单与身份，禁止调用方复用同一份业务数据。"""

    if kwargs.pop("order_id", None) is not None:
        raise ExperimentExecutionError(
            "对比实验不允许复用同一个 order_id：两侧必须使用独立合成订单"
        )
    kwargs.pop("tenant_id", None)
    kwargs.pop("user_id", None)
    kwargs.pop("session_factory", None)


async def run_prompt_experiment(
    *,
    baseline_prompt: PromptVariant,
    candidate_prompt: PromptVariant,
    experiment_prefix: str = "agent-prompt",
    experiment: str = "prompt",
    tenant_id: UUID | None = None,
    user_id: UUID | None = None,
    session_factory=None,
    order_spec: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict:
    """Prompt 对比：固定数据集、模型与检索参数，只换 Prompt 版本。

    两个分支各自持有独立合成订单，避免一侧的退款草稿预占另一侧额度。
    """

    from evaluation.agent.runner import run_evaluation

    _strip_shared_identity(kwargs)
    mode = kwargs.get("mode", "mock")
    active_factory = session_factory or AsyncSessionLocal
    baseline_iso, candidate_iso, isolation = await _prepare_isolation(
        experiment=experiment,
        mode=mode,
        tenant_id=tenant_id,
        user_id=user_id,
        session_factory=active_factory if mode == "real" else None,
        spec=order_spec,
    )

    shared: dict[str, Any] = {
        **kwargs,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "session_factory": active_factory,
    }
    try:
        baseline = await run_evaluation(
            **shared,
            order_id=UUID(baseline_iso.order_id) if baseline_iso.order_id else None,
            prompt_variant=baseline_prompt,
            experiment_name=f"{experiment_prefix}:{baseline_prompt.name}",
        )
        candidate = await run_evaluation(
            **shared,
            order_id=UUID(candidate_iso.order_id) if candidate_iso.order_id else None,
            prompt_variant=candidate_prompt,
            experiment_name=f"{experiment_prefix}:{candidate_prompt.name}",
        )
    except Exception as exc:  # noqa: BLE001 - 失败也要带出隔离信息供审计
        raise ExperimentExecutionError(
            f"Prompt 对比实验执行失败：{type(exc).__name__}", isolation
        ) from exc

    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "prompt"
    comparison["isolation"] = isolation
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
    experiment: str = "model",
    tenant_id: UUID | None = None,
    user_id: UUID | None = None,
    session_factory=None,
    order_spec: dict[str, Any] | None = None,
    real_model: bool = False,
    **kwargs: Any,
) -> dict:
    """模型对比：固定数据集、Prompt 与检索参数，只换模型。

    与 Prompt 实验相同：两侧订单独立、初始状态等价，互不预占额度。
    """

    from evaluation.agent.runner import run_evaluation

    _strip_shared_identity(kwargs)
    mode = kwargs.get("mode", "mock")
    active_factory = session_factory or AsyncSessionLocal
    baseline_iso, candidate_iso, isolation = await _prepare_isolation(
        experiment=experiment,
        mode=mode,
        tenant_id=tenant_id,
        user_id=user_id,
        session_factory=active_factory if mode == "real" else None,
        spec=order_spec,
    )

    shared: dict[str, Any] = {
        **kwargs,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "session_factory": active_factory,
        "real_model": real_model,
    }
    try:
        baseline = await run_evaluation(
            **shared,
            order_id=UUID(baseline_iso.order_id) if baseline_iso.order_id else None,
            model_factory=baseline_model_factory,
            model_name=baseline_model_name,
            experiment_name=f"{experiment_prefix}:{baseline_model_name}",
        )
        candidate = await run_evaluation(
            **shared,
            order_id=UUID(candidate_iso.order_id) if candidate_iso.order_id else None,
            model_factory=candidate_model_factory,
            model_name=candidate_model_name,
            experiment_name=f"{experiment_prefix}:{candidate_model_name}",
        )
    except Exception as exc:  # noqa: BLE001 - 失败也要带出隔离信息供审计
        raise ExperimentExecutionError(
            f"模型对比实验执行失败：{type(exc).__name__}", isolation
        ) from exc

    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "model"
    comparison["isolation"] = isolation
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
    # RAG 报告本身不声明指标版本：分别固定到同一版本再比较，避免因缺少
    # 版本而被判定为不可比较；不修改 RAG 评估体系本身。
    for report in (baseline, candidate):
        meta = report.setdefault("meta", {})
        meta.setdefault("metrics_version", RAG_METRICS_VERSION)
    comparison = compare_reports(baseline, candidate)
    comparison["experiment"] = "retrieval"
    comparison["baseline_report"] = baseline["meta"]["evaluation_run_id"]
    comparison["candidate_report"] = candidate["meta"]["evaluation_run_id"]
    comparison["experiment_prefix"] = experiment_prefix
    return comparison


__all__ = [
    "BranchIsolation",
    "DEFAULT_ORDER_SPEC",
    "ExperimentConfig",
    "ExperimentExecutionError",
    "assert_initial_state_equal",
    "collect_ratio_metrics",
    "compare_reports",
    "create_branch_order",
    "format_comparison",
    "resolve_prompt",
    "run_model_experiment",
    "run_prompt_experiment",
    "run_retrieval_experiment",
    "scripted_branch_isolation",
]
