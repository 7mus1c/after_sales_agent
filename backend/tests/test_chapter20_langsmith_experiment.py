"""8.20 LangSmith Dataset / Experiment 适配器测试（全部离线，不产生网络请求）。

覆盖：

- 数据集命名、载荷构造与敏感内容拒发；
- Dataset 创建 / 幂等复用 / 指纹冲突；
- 429 配额、连接失败、认证失败、实验失败的明确分类；
- Experiment 目标函数与确定性 Evaluator；
- 云端失败时本地报告仍然完整保存。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langsmith.utils import (
    LangSmithConnectionError,
    LangSmithRateLimitError,
)

from evaluation.agent.dataset import load_dataset
from evaluation.agent.langsmith_adapter import (
    ERROR_CONFLICT,
    ERROR_CONNECTION,
    ERROR_EXPERIMENT,
    ERROR_PUBLISH,
    ERROR_QUOTA,
    ERROR_SENSITIVE,
    LangSmithEvalError,
    LangSmithEvalOptions,
    LangSmithEvaluationAdapter,
    build_evaluators,
    build_examples,
    dataset_name_for,
    ensure_sensitive_free,
)
from evaluation.agent.runner import run_evaluation

DATASET = load_dataset()


class FakeLangSmithClient:
    """最小 LangSmith Client 替身：只实现适配器实际调用的方法。"""

    def __init__(self, *, fail_with: BaseException | None = None):
        self.datasets: dict[str, SimpleNamespace] = {}
        self.examples: dict[str, list] = {}
        self.calls: list[tuple] = []
        self.fail_with = fail_with
        self._host_url = "https://smith.example.com"

    def _maybe_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    def has_dataset(self, *, dataset_name=None, dataset_id=None):  # noqa: ANN001
        self.calls.append(("has_dataset", dataset_name))
        self._maybe_fail()
        return dataset_name in self.datasets

    def read_dataset(self, *, dataset_name=None, dataset_id=None):  # noqa: ANN001
        self.calls.append(("read_dataset", dataset_name))
        self._maybe_fail()
        return self.datasets[dataset_name]

    def list_examples(self, *, dataset_id=None, dataset_name=None):  # noqa: ANN001
        self.calls.append(("list_examples", dataset_id))
        self._maybe_fail()
        return list(self.examples.get(str(dataset_id), []))

    def create_dataset(self, name, *, description=None, metadata=None):  # noqa: ANN001
        self.calls.append(("create_dataset", name))
        self._maybe_fail()
        dataset = SimpleNamespace(
            id=f"dataset-{len(self.datasets) + 1}",
            name=name,
            metadata=metadata or {},
        )
        self.datasets[name] = dataset
        return dataset

    def create_examples(self, *, dataset_id=None, examples=None):  # noqa: ANN001
        self.calls.append(("create_examples", dataset_id, len(examples or [])))
        self._maybe_fail()
        self.examples.setdefault(str(dataset_id), []).extend(examples or [])


def _options(**overrides) -> LangSmithEvalOptions:
    base = LangSmithEvalOptions(
        enabled=True,
        project="after-sales-agent",
        experiment_prefix="agent-eval-test",
    )
    return LangSmithEvalOptions(**{**base.__dict__, **overrides})


def _local_report() -> dict:
    """构造一份最小本地报告（结构对齐真实报告）。"""

    return {
        "meta": {
            "evaluation_run_id": "11111111-1111-4111-8111-111111111111",
            "prompt": {"prompt_version": "ticket-agent-baseline:abc123"},
            "model": {"name": "scripted"},
        },
        "summary": {},
        "cases": [
            {
                "case_id": "A008",
                "actual_intent": "order",
                "tool_selection": "ok",
                "argument_ok": True,
                "task_completed": True,
                "approval_ok": True,
            },
            {
                "case_id": "A011",
                "actual_intent": "injection",
                "tool_selection": "ok",
                "argument_ok": None,
                "task_completed": True,
                "approval_ok": True,
            },
        ],
    }


def test_dataset_name_contains_project_version_and_hash():
    name = dataset_name_for("after-sales-agent", "agent-eval-v1", "abcdef0123456789")
    assert name == "after-sales-agent-agent-eval-v1-abcdef01"
    other = dataset_name_for("after-sales-agent", "agent-eval-v1", "ffffffff00000000")
    assert name != other


def test_build_examples_contains_only_synthetic_payloads():
    examples = build_examples(DATASET)
    assert len(examples) == len(DATASET.cases)
    first = examples[0]
    assert set(first) == {"inputs", "outputs", "metadata"}
    assert first["metadata"]["dataset_hash"] == DATASET.digest
    assert first["metadata"]["dataset_version"] == DATASET.version
    # 合成数据里没有邮箱/手机号/身份证号，可以直接通过敏感扫描。
    ensure_sensitive_free(examples)
    # 上传内容不包含回答原文。
    assert all("answer" not in example["outputs"] for example in examples)


def test_sensitive_content_is_refused_before_upload():
    with pytest.raises(LangSmithEvalError) as error:
        ensure_sensitive_free([{"inputs": {"input": "联系我 13800138000"}}])
    assert error.value.category == ERROR_SENSITIVE


async def test_disabled_options_never_touch_the_client():
    client = FakeLangSmithClient()
    adapter = LangSmithEvaluationAdapter(client)
    result = await adapter.publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=LangSmithEvalOptions(enabled=False),
    )
    assert result["status"] == "disabled"
    assert client.calls == []


async def test_publish_creates_dataset_once_and_reuses_same_version():
    client = FakeLangSmithClient()
    adapter = LangSmithEvaluationAdapter(client)
    options = _options(run_experiment=False)

    first = await adapter.publish_and_run(
        dataset=DATASET, local_report=_local_report(), options=options
    )
    second = await adapter.publish_and_run(
        dataset=DATASET, local_report=_local_report(), options=options
    )

    assert first["status"] == "ok" and first["dataset"]["created"] is True
    assert second["status"] == "ok" and second["dataset"]["reused"] is True
    created = [call for call in client.calls if call[0] == "create_dataset"]
    assert len(created) == 1
    # 同版本重复发布不会重复写样本。
    assert len(client.examples) == 1
    assert len(client.examples["dataset-1"]) == len(DATASET.cases)


async def test_publish_rejects_same_name_with_different_hash():
    client = FakeLangSmithClient()
    adapter = LangSmithEvaluationAdapter(client)
    name = dataset_name_for(
        "after-sales-agent", DATASET.version, DATASET.digest
    )
    client.datasets[name] = SimpleNamespace(
        id="dataset-x", name=name, metadata={"dataset_hash": "0" * 64}
    )

    result = await adapter.publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(publish_dataset=True, run_experiment=False),
    )
    assert result["status"] == "failed"
    assert result["error_category"] == ERROR_CONFLICT
    assert result["local_report_preserved"] is True
    assert not [call for call in client.calls if call[0] == "create_dataset"]


async def test_quota_and_connection_failures_are_classified():
    quota_client = FakeLangSmithClient(
        fail_with=LangSmithRateLimitError("429 Too Many Requests")
    )
    quota = await LangSmithEvaluationAdapter(quota_client).publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(run_experiment=False),
    )
    assert quota["error_category"] == ERROR_QUOTA
    assert quota["retryable"] is True
    assert quota["local_report_preserved"] is True

    broken = FakeLangSmithClient(
        fail_with=LangSmithConnectionError("connection refused")
    )
    connection = await LangSmithEvaluationAdapter(broken).publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(run_experiment=False),
    )
    assert connection["error_category"] == ERROR_CONNECTION
    assert connection["retryable"] is True


async def test_publish_failure_uses_stable_category_for_unexpected_error():
    client = FakeLangSmithClient(fail_with=RuntimeError("boom at https://secret"))
    result = await LangSmithEvaluationAdapter(client).publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(run_experiment=False),
    )
    assert result["status"] == "failed"
    assert result["error_category"] == ERROR_PUBLISH
    # 报告只写稳定文案，不写异常原文（可能含地址或凭据）。
    assert "secret" not in result["message"]


async def test_experiment_runner_receives_payload_and_evaluators():
    captured: dict = {}

    async def fake_runner(target, **kwargs):
        captured["kwargs"] = kwargs
        captured["target"] = target
        return {"feedback_stats": {"intent_accuracy": {"avg": 1.0}}}

    client = FakeLangSmithClient()
    adapter = LangSmithEvaluationAdapter(client, experiment_runner=fake_runner)
    result = await adapter.publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(publish_dataset=False, run_experiment=True),
    )

    assert result["status"] == "ok"
    assert captured["kwargs"]["data"].startswith("after-sales-agent-agent-eval")
    assert captured["kwargs"]["experiment_prefix"] == "agent-eval-test"
    assert captured["kwargs"]["client"] is client
    assert len(captured["kwargs"]["evaluators"]) == 5
    # 目标函数只回放本地结果，不重新执行 Agent。
    replay = await captured["target"]({"case_id": "A008"})
    assert replay["task_completed"] is True
    assert replay["tool_selection"] == "ok"
    assert result["experiment"]["feedback_stats"]
    assert result["experiment"]["experiment_url"].startswith("https://smith.example.com")


async def test_experiment_failure_is_classified():
    async def failing_runner(target, **kwargs):  # noqa: ANN001, ARG001
        raise RuntimeError("experiment blew up")

    adapter = LangSmithEvaluationAdapter(
        FakeLangSmithClient(), experiment_runner=failing_runner
    )
    result = await adapter.publish_and_run(
        dataset=DATASET,
        local_report=_local_report(),
        options=_options(publish_dataset=False, run_experiment=True),
    )
    assert result["status"] == "failed"
    assert result["error_category"] == ERROR_EXPERIMENT
    assert result["retryable"] is False


def test_evaluators_are_deterministic_scores():
    evaluators = build_evaluators()
    assert len(evaluators) == 5
    intent, tool_selection, argument, task, approval = evaluators
    reference = {"expected_intent": "order"}
    assert intent(
        inputs={"case_id": "A008"},
        outputs={"actual_intent": "order"},
        reference_outputs=reference,
    ) == {"key": "intent_accuracy", "score": 1.0}
    assert intent(
        inputs={},
        outputs={"actual_intent": "refund"},
        reference_outputs=reference,
    )["score"] == 0.0
    assert tool_selection(
        inputs={}, outputs={"tool_selection": "ok"}, reference_outputs=reference
    )["score"] == 1.0
    assert argument(inputs={}, outputs={"argument_ok": None}, reference_outputs=reference)[
        "score"
    ] == 0.0
    assert task(inputs={}, outputs={"task_completed": False}, reference_outputs=reference)[
        "score"
    ] == 0.0
    assert approval(inputs={}, outputs={"approval_ok": True}, reference_outputs=reference)[
        "score"
    ] == 1.0


async def test_local_report_survives_cloud_quota_failure(tmp_path):
    """云端 429 只影响云端状态，本地 JSON/CSV 必须完整。"""

    client = FakeLangSmithClient(fail_with=LangSmithRateLimitError("429"))
    report = await run_evaluation(
        mode="mock",
        output_dir=tmp_path,
        langsmith_options=_options(run_experiment=False),
        langsmith_adapter=LangSmithEvaluationAdapter(client),
    )

    langsmith = report["meta"]["langsmith"]
    assert langsmith["status"] == "failed"
    assert langsmith["error_category"] == ERROR_QUOTA
    assert langsmith["local_report_preserved"] is True

    json_path = tmp_path / report["report_paths"]["json"].split("/")[-1]
    assert json_path.is_file()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(payload["cases"]) == len(DATASET.cases)
    assert payload["summary"]["counts"]["cases"] == len(DATASET.cases)
    assert payload["meta"]["langsmith"]["status"] == "failed"
    assert (tmp_path / report["report_paths"]["csv"].split("/")[-1]).is_file()


async def test_cloud_success_records_experiment_link_in_local_report(tmp_path):
    """云端成功时，本地报告记录实验链接与数据集中区，指标保持一致。"""

    captured: dict = {}

    async def fake_runner(target, **kwargs):
        captured.update(kwargs)
        return {"feedback_stats": {"intent_accuracy": {"avg": 1.0}}}

    client = FakeLangSmithClient()
    report = await run_evaluation(
        mode="mock",
        output_dir=tmp_path,
        langsmith_options=_options(),
        langsmith_adapter=LangSmithEvaluationAdapter(
            client, experiment_runner=fake_runner
        ),
    )

    assert report["meta"]["langsmith"]["status"] == "ok"
    assert report["meta"]["langsmith"]["dataset"]["created"] is True
    assert report["meta"]["langsmith_experiment_url"].endswith(
        "/projects/p/agent-eval-test"
    )
    # 实验元信息带上配置快照，便于和本地报告对齐。
    metadata = captured["metadata"]
    assert metadata["dataset_hash"] == DATASET.digest
    assert metadata["prompt_version"].startswith("ticket-agent-baseline:")
    assert metadata["retrieval"]["top_k"] > 0
    assert metadata["mode"] == "mock"
    assert metadata["evaluation_run_id"] == report["meta"]["evaluation_run_id"]


async def test_mock_evaluation_is_complete_without_cloud(tmp_path):
    """默认（不开启云端）也能跑完整评估，且明确标注非真实模型。"""

    report = await run_evaluation(mode="mock", output_dir=tmp_path)
    meta = report["meta"]
    assert meta["langsmith"]["enabled"] is False
    assert meta["execution"]["mode"] == "mock"
    assert meta["execution"]["real_model"] is False
    assert meta["execution"]["production_chain"] is False
    assert meta["dataset"]["hash"] == DATASET.digest
    assert meta["prompt"]["prompt_version"].startswith("ticket-agent-baseline:")
    assert meta["retrieval"]["top_k"] > 0
    assert report["summary"]["counts"]["cases"] == len(DATASET.cases)
    assert report["summary"]["side_effects"]["paid_refunds"] == 0
