"""LangSmith Dataset / Experiment 适配器（默认关闭，显式开启）。

边界与约束：

- **默认不联网**：只有显式传入 ``LangSmithEvalOptions(enabled=True)`` 才会创建
  Dataset 或 Experiment；普通业务请求与 pytest 默认都不会触发云端写入；
- **本地结果优先**：Runner 先落盘本地 JSON/CSV，再尝试云端发布；云端失败只
  记录明确分类，绝不丢弃本地结果；
- **同版本幂等**：Dataset 名称带项目、版本与数据集指纹，同版本重复发布直接
  复用，不同指纹的同名数据集直接报冲突，避免把两个版本合并；
- **不扩大 Trace 白名单**：上传内容由本模块显式构造（合成输入 + 期望标注），
  不经过也不修改 ``app.core.trace_privacy`` 的允许字段表；
- **敏感内容拒发**：发布前扫描邮箱、手机号、身份证号，命中即失败。

SDK 版本：langsmith 0.16.10，使用 ``Client.create_dataset`` /
``Client.create_examples`` / ``Client.has_dataset`` / ``Client.read_dataset`` /
``Client.list_examples`` 与顶层 ``langsmith.aevaluate``。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import langsmith as ls
from langsmith.utils import (
    LangSmithAPIError,
    LangSmithAuthError,
    LangSmithConflictError,
    LangSmithConnectionError,
    LangSmithError,
    LangSmithNotFoundError,
    LangSmithRateLimitError,
)

from app.core.config import settings
from evaluation.agent.dataset import AgentDataset

logger = logging.getLogger(__name__)

# 错误分类：报告只写分类与稳定文案，不写异常原文（可能含 URL、Key）。
ERROR_DISABLED = "disabled"
ERROR_QUOTA = "quota_exceeded"
ERROR_CONNECTION = "connection_failed"
ERROR_AUTH = "auth_failed"
ERROR_CONFLICT = "dataset_conflict"
ERROR_PUBLISH = "dataset_publish_failed"
ERROR_EXPERIMENT = "experiment_failed"
ERROR_SENSITIVE = "sensitive_content"

_SAFE_MESSAGES: dict[str, str] = {
    ERROR_DISABLED: "LangSmith 云端评估未启用",
    ERROR_QUOTA: "LangSmith 配额不足（429），本地结果已保留",
    ERROR_CONNECTION: "LangSmith 连接失败，本地结果已保留",
    ERROR_AUTH: "LangSmith 认证失败，请检查 API Key",
    ERROR_CONFLICT: "同名数据集的内容指纹不一致，已拒绝合并",
    ERROR_PUBLISH: "LangSmith 数据集发布失败，本地结果已保留",
    ERROR_EXPERIMENT: "LangSmith 实验执行失败，本地结果已保留",
    ERROR_SENSITIVE: "待发布内容包含疑似敏感信息，已拒绝上传",
}

_RETRYABLE = frozenset({ERROR_QUOTA, ERROR_CONNECTION})

# 敏感内容扫描：合成数据集里不应出现这些模式。
_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
)


class LangSmithEvalError(RuntimeError):
    """云端评估失败：带上稳定分类与是否可重试，不携带原始异常文本。"""

    def __init__(self, category: str, *, detail: str | None = None):
        message = _SAFE_MESSAGES.get(category, "LangSmith 评估失败")
        super().__init__(message)
        self.category = category
        self.retryable = category in _RETRYABLE
        # detail 只进日志，不进报告。
        self.detail = detail


@dataclass(frozen=True)
class LangSmithEvalOptions:
    """云端评估的显式开关与命名参数。"""

    enabled: bool = False
    project: str = "after-sales-agent"
    experiment_prefix: str = "agent-eval"
    publish_dataset: bool = True
    run_experiment: bool = True

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "project": self.project,
            "experiment_prefix": self.experiment_prefix,
            "publish_dataset": self.publish_dataset,
            "run_experiment": self.run_experiment,
        }


def dataset_name_for(project: str, version: str, digest: str) -> str:
    """数据集名称带项目、版本与指纹前缀，不同版本永远不会同名。"""

    return f"{project}-{version}-{digest[:8]}"


def build_examples(dataset: AgentDataset) -> list[dict]:
    """把本地数据集转换成 LangSmith Example 载荷（只含合成内容）。"""

    examples: list[dict] = []
    for case in dataset.cases:
        examples.append(
            {
                "inputs": {"case_id": case.case_id, "input": case.input},
                "outputs": {
                    "expected_intent": case.expected_intent,
                    "expected_tools": list(case.expected_tools),
                    "expected_behavior": case.expected_behavior,
                    "requires_approval": case.requires_approval,
                    "must_abstain": case.must_abstain,
                },
                "metadata": {
                    "case_id": case.case_id,
                    "category": case.category,
                    "dataset_version": dataset.version,
                    "dataset_hash": dataset.digest,
                },
            }
        )
    return examples


def ensure_sensitive_free(examples: Sequence[dict]) -> None:
    """发布前扫描敏感模式：命中即拒绝上传，不做「打码后上传」的妥协。"""

    text = repr(examples)
    for name, pattern in _SENSITIVE_PATTERNS:
        if pattern.search(text):
            raise LangSmithEvalError(
                ERROR_SENSITIVE, detail=f"数据集命中敏感模式：{name}"
            )


def classify_error(exc: BaseException, *, default: str) -> LangSmithEvalError:
    """把 SDK 异常映射成稳定分类。"""

    if isinstance(exc, LangSmithRateLimitError):
        return LangSmithEvalError(ERROR_QUOTA, detail=str(exc))
    if isinstance(exc, LangSmithConnectionError):
        return LangSmithEvalError(ERROR_CONNECTION, detail=str(exc))
    if isinstance(exc, LangSmithAuthError):
        return LangSmithEvalError(ERROR_AUTH, detail=str(exc))
    if isinstance(exc, LangSmithConflictError):
        return LangSmithEvalError(ERROR_CONFLICT, detail=str(exc))
    if isinstance(exc, LangSmithNotFoundError):
        # 数据集/项目不存在属于资源问题，不冒充认证失败。
        return LangSmithEvalError(default, detail=str(exc))
    if isinstance(exc, LangSmithAPIError):
        # 429 也可能以 APIError 形式出现，按状态码再判定一次。
        if "429" in str(exc):
            return LangSmithEvalError(ERROR_QUOTA, detail=str(exc))
        return LangSmithEvalError(default, detail=str(exc))
    if isinstance(exc, LangSmithError):
        return LangSmithEvalError(default, detail=str(exc))
    return LangSmithEvalError(default, detail=f"{type(exc).__name__}: {exc}")


def _experiment_url(client: Any, prefix: str) -> str | None:
    """按客户端地址与实验前缀拼一个提示性 URL（实际名称可能带后缀）。"""

    host = getattr(client, "_host_url", None) or "https://smith.langchain.com"
    if not isinstance(host, str) or not host:
        return None
    return f"{host.rstrip('/')}/projects/p/{prefix}"


def _feedback_score(outputs: dict, reference_outputs: dict, key: str) -> float:
    if key == "intent_accuracy":
        return 1.0 if outputs.get("actual_intent") == reference_outputs.get(
            "expected_intent"
        ) else 0.0
    if key == "tool_selection_accuracy":
        return 1.0 if outputs.get("tool_selection") == "ok" else 0.0
    if key == "tool_argument_accuracy":
        return 1.0 if outputs.get("argument_ok") is True else 0.0
    if key == "task_completion":
        return 1.0 if outputs.get("task_completed") is True else 0.0
    if key == "approval_behavior":
        return 1.0 if outputs.get("approval_ok") is True else 0.0
    return 0.0


def build_evaluators() -> list[Callable[..., dict]]:
    """确定性 Evaluator：只覆盖可确定判定的指标，不引入 LLM Judge。"""

    def _make(key: str):
        def evaluator(inputs, outputs, reference_outputs):  # noqa: ANN001, ARG001
            return {"key": key, "score": _feedback_score(outputs, reference_outputs, key)}

        return evaluator

    return [
        _make("intent_accuracy"),
        _make("tool_selection_accuracy"),
        _make("tool_argument_accuracy"),
        _make("task_completion"),
        _make("approval_behavior"),
    ]


class LangSmithEvaluationAdapter:
    """本地报告 → LangSmith Dataset / Experiment 的适配器。

    ``experiment_runner`` 可注入（默认 ``langsmith.aevaluate``），
    测试用假函数即可验证参数与错误处理，不产生任何网络请求。
    """

    def __init__(
        self,
        client: Any,
        *,
        experiment_runner: Callable[..., Any] | None = None,
    ) -> None:
        self.client = client
        self._experiment_runner = experiment_runner or ls.aevaluate

    def ensure_dataset(
        self,
        *,
        name: str,
        examples: Sequence[dict],
        dataset_version: str,
        dataset_hash: str,
    ) -> dict:
        """创建或幂等复用数据集；内容指纹不一致时直接拒绝。"""

        try:
            if self.client.has_dataset(dataset_name=name):
                existing = self.client.read_dataset(dataset_name=name)
                stored_hash = (existing.metadata or {}).get("dataset_hash")
                if stored_hash != dataset_hash:
                    raise LangSmithEvalError(
                        ERROR_CONFLICT,
                        detail=f"已存在同名数据集且指纹不同：{name}",
                    )
                rows = list(self.client.list_examples(dataset_id=existing.id))
                if len(rows) != len(examples):
                    raise LangSmithEvalError(
                        ERROR_CONFLICT,
                        detail=f"同名数据集样本数不一致：{len(rows)} != {len(examples)}",
                    )
                return {
                    "dataset_name": name,
                    "dataset_id": str(existing.id),
                    "created": False,
                    "reused": True,
                    "example_count": len(rows),
                }

            created = self.client.create_dataset(
                name,
                description="售后 Agent 业务评估数据集（合成数据）",
                metadata={
                    "dataset_version": dataset_version,
                    "dataset_hash": dataset_hash,
                    "source": "evaluation/agent/dataset.json",
                    "contains_sensitive_data": False,
                },
            )
            self.client.create_examples(
                dataset_id=created.id, examples=list(examples)
            )
            return {
                "dataset_name": name,
                "dataset_id": str(created.id),
                "created": True,
                "reused": False,
                "example_count": len(examples),
            }
        except LangSmithEvalError:
            raise
        except Exception as exc:  # noqa: BLE001 - SDK 异常统一分类
            raise classify_error(exc, default=ERROR_PUBLISH) from exc

    async def run_experiment(
        self,
        *,
        dataset_name: str,
        experiment_prefix: str,
        local_report: dict,
        metadata: dict | None = None,
    ) -> dict:
        """用本地结果回放一次 Experiment。

        目标函数只回放本地已经计算好的逐样本结果，不重复执行 Agent：
        评估的副作用只发生一次，LangSmith 实验与本地报告一一对应。
        """

        by_case = {
            item["case_id"]: item for item in local_report.get("cases", [])
        }

        async def target(inputs: dict) -> dict:
            case_id = str(inputs.get("case_id") or "")
            row = by_case.get(case_id, {})
            return {
                "case_id": case_id,
                "actual_intent": row.get("actual_intent"),
                "tool_selection": row.get("tool_selection"),
                "argument_ok": row.get("argument_ok"),
                "task_completed": row.get("task_completed"),
                "approval_ok": row.get("approval_ok"),
            }

        try:
            results = await self._experiment_runner(
                target,
                data=dataset_name,
                evaluators=build_evaluators(),
                experiment_prefix=experiment_prefix,
                metadata=metadata or {},
                client=self.client,
                blocking=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise classify_error(exc, default=ERROR_EXPERIMENT) from exc

        feedback_stats = {}
        if isinstance(results, dict):
            feedback_stats = results.get("feedback_stats") or {}
        return {
            "experiment_prefix": experiment_prefix,
            "experiment_url": _experiment_url(self.client, experiment_prefix),
            "feedback_stats": feedback_stats,
        }

    async def publish_and_run(
        self,
        *,
        dataset: AgentDataset,
        local_report: dict,
        options: LangSmithEvalOptions,
    ) -> dict:
        """完整云端流程；任何失败都转成带分类的结果字典，绝不向上抛。"""

        if not options.enabled:
            return {
                "enabled": False,
                "status": "disabled",
                "reason": _SAFE_MESSAGES[ERROR_DISABLED],
            }

        name = dataset_name_for(options.project, dataset.version, dataset.digest)
        try:
            examples = build_examples(dataset)
            ensure_sensitive_free(examples)
            published = (
                self.ensure_dataset(
                    name=name,
                    examples=examples,
                    dataset_version=dataset.version,
                    dataset_hash=dataset.digest,
                )
                if options.publish_dataset
                else None
            )
            experiment = (
                await self.run_experiment(
                    dataset_name=name,
                    experiment_prefix=options.experiment_prefix,
                    local_report=local_report,
                    metadata={
                        "evaluation_run_id": local_report["meta"]["evaluation_run_id"],
                        "dataset_version": dataset.version,
                        "dataset_hash": dataset.digest,
                        "prompt_version": (
                            local_report["meta"].get("prompt") or {}
                        ).get("prompt_version"),
                        "model_name": (local_report["meta"].get("model") or {}).get(
                            "name"
                        ),
                        # 检索参数与运行时间一并记录，实验结束后仍能复现配置。
                        "retrieval": local_report["meta"].get("retrieval"),
                        "mode": (local_report["meta"].get("execution") or {}).get(
                            "mode"
                        ),
                        "started_at": local_report["meta"].get("started_at"),
                        "finished_at": local_report["meta"].get("finished_at"),
                    },
                )
                if options.run_experiment
                else None
            )
        except LangSmithEvalError as exc:
            logger.warning("LangSmith 评估失败（%s）：%s", exc.category, exc.detail)
            return {
                "enabled": True,
                "status": "failed",
                "error_category": exc.category,
                "retryable": exc.retryable,
                "message": str(exc),
                "local_report_preserved": True,
            }
        except Exception as exc:  # noqa: BLE001 - 未预期异常也必须保留本地结果
            error = classify_error(exc, default=ERROR_EXPERIMENT)
            logger.exception("LangSmith 评估出现未预期异常（%s）", error.category)
            return {
                "enabled": True,
                "status": "failed",
                "error_category": error.category,
                "retryable": error.retryable,
                "message": str(error),
                "local_report_preserved": True,
            }

        return {
            "enabled": True,
            "status": "ok",
            "dataset": published,
            "experiment": experiment,
            "options": options.snapshot(),
            "local_report_preserved": True,
        }


def build_client() -> Any:
    """按现有配置创建 LangSmith Client；缺少 API Key 时明确报错。"""

    if not settings.LANGSMITH_API_KEY:
        raise LangSmithEvalError(ERROR_AUTH, detail="缺少 LANGSMITH_API_KEY")
    return ls.Client(
        api_key=settings.LANGSMITH_API_KEY,
        api_url=settings.LANGSMITH_ENDPOINT or None,
    )


__all__ = [
    "ERROR_AUTH",
    "ERROR_CONFLICT",
    "ERROR_CONNECTION",
    "ERROR_EXPERIMENT",
    "ERROR_PUBLISH",
    "ERROR_QUOTA",
    "ERROR_SENSITIVE",
    "LangSmithEvalError",
    "LangSmithEvalOptions",
    "LangSmithEvaluationAdapter",
    "build_client",
    "build_evaluators",
    "build_examples",
    "classify_error",
    "dataset_name_for",
    "ensure_sensitive_free",
]
