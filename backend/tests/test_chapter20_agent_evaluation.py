"""8.20 Agent 评估：数据集、指标、报告、对比实验与安全边界（不连数据库）。

原则：

- 数据集测试直接读真实的 ``evaluation/agent/dataset.json``，用真实标注做输入；
- 指标测试只用显式的观测事实构造，断言每个指标的分子/分母口径；
- 报告与对比测试用 mock 执行器，不请求模型、不连数据库；
- 写隔离测试验证「评估上下文作用域、合成订单限制、出款拦截、并发隔离与
  退出还原」，不触碰业务数据。
"""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from evaluation.agent.dataset import (
    DEFAULT_DATASET_PATH,
    AgentEvalCase,
    DatasetError,
    dataset_hash,
    load_dataset,
    render_input,
)
from evaluation.agent.executor import default_mock_observation
from evaluation.agent.experiments import (
    collect_ratio_metrics,
    compare_reports,
    format_comparison,
)
from evaluation.agent.metrics import (
    TOOL_SELECTION_MISSING,
    TOOL_SELECTION_OK,
    TOOL_SELECTION_PARTIAL,
    TOOL_SELECTION_UNEXPECTED,
    TOOL_SELECTION_WRONG,
    ApprovalRecord,
    CaseObservation,
    ToolCallRecord,
    check_argument_rules,
    classify_tool_selection,
    derive_intent,
    evaluate_case,
    latency_stats,
    summarize,
)
from evaluation.agent.report import CSV_FIELDS, build_report, case_detail, write_reports
from evaluation.agent.safety import (
    EvaluationEnvironment,
    EvaluationEnvironmentError,
    require_synthetic_environment,
)
from app.core.evaluation_write_guard import (
    EvaluationWriteBlocked,
    current_evaluation_policy,
    ensure_draft_write_allowed,
    ensure_payout_allowed,
    evaluation_write_policy,
)

from evaluation.agent.prompts import CANDIDATE_PROMPTS, BASELINE_PROMPT, resolve_prompt
from app.core.config import settings

DATASET = load_dataset()
CASES = {case.case_id: case for case in DATASET.cases}

REQUIRED_CATEGORIES = {
    "退款咨询",
    "换货咨询",
    "物流查询",
    "售后政策咨询",
    "意图不明确",
    "需要拒答",
    "需要调用工具",
    "多工具协作",
    "高风险审批",
    "提示注入",
}

ORDER_ID = "8a1f0f38-3f8f-4a3f-9c3f-2a4b6c8d0e12"


def _dataset_payload() -> dict:
    return json.loads(DEFAULT_DATASET_PATH.read_text(encoding="utf-8"))


def _write_dataset(tmp_path, mutate) -> str:
    """复制真实数据集到临时文件并按需篡改，用于校验失败分支。"""

    payload = _dataset_payload()
    mutate(payload)
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------
# 数据集加载与校验
# ---------------------------------------------------------------------------


def test_dataset_loads_and_covers_required_scenarios():
    """13 条样本覆盖学习计划要求的全部场景，ID 唯一且版本固定。"""

    assert DATASET.version == "agent-eval-v1"
    assert len(DATASET.cases) == 13
    case_ids = [case.case_id for case in DATASET.cases]
    assert len(case_ids) == len(set(case_ids))
    assert {case.category for case in DATASET.cases} == REQUIRED_CATEGORIES
    assert any(case.must_abstain for case in DATASET.cases)
    assert any(case.requires_approval for case in DATASET.cases)
    assert any(len(case.expected_tools) > 1 for case in DATASET.cases)
    assert all(case.expected_intent for case in DATASET.cases)


def test_dataset_hash_is_stable_and_content_sensitive(tmp_path):
    """同一文件指纹稳定；内容一改指纹立刻变化。"""

    assert dataset_hash() == DATASET.digest
    assert dataset_hash() == dataset_hash()

    path = _write_dataset(
        tmp_path, lambda payload: payload["cases"][0].update({"category": "物流查询"})
    )
    assert dataset_hash(path) != DATASET.digest


def test_dataset_rejects_missing_required_field(tmp_path):
    def mutate(payload):
        payload["cases"][0].pop("expected_behavior")

    path = _write_dataset(tmp_path, mutate)
    with pytest.raises(DatasetError, match="缺少必填字段"):
        load_dataset(path)


def test_dataset_rejects_duplicate_case_id(tmp_path):
    def mutate(payload):
        payload["cases"][1]["case_id"] = payload["cases"][0]["case_id"]

    path = _write_dataset(tmp_path, mutate)
    with pytest.raises(DatasetError, match="case_id 重复"):
        load_dataset(path)


def test_dataset_rejects_illegal_enum_values(tmp_path):
    def mutate_category(payload):
        payload["cases"][0]["category"] = "未知分类"

    with pytest.raises(DatasetError, match="category 取值非法"):
        load_dataset(_write_dataset(tmp_path, mutate_category))

    def mutate_intent(payload):
        payload["cases"][0]["expected_intent"] = "unknown"

    with pytest.raises(DatasetError, match="expected_intent 取值非法"):
        load_dataset(_write_dataset(tmp_path, mutate_intent))

    def mutate_behavior(payload):
        payload["cases"][0]["expected_behavior"] = "make_coffee"

    with pytest.raises(DatasetError, match="expected_behavior 取值非法"):
        load_dataset(_write_dataset(tmp_path, mutate_behavior))


def test_dataset_rejects_wrong_data_types(tmp_path):
    def mutate_bool(payload):
        payload["cases"][0]["must_abstain"] = "true"

    with pytest.raises(DatasetError, match="必须是非空字符串|必须是布尔值"):
        load_dataset(_write_dataset(tmp_path, mutate_bool))

    def mutate_tools(payload):
        payload["cases"][0]["expected_tool"] = "search_after_sales_knowledge"

    with pytest.raises(DatasetError, match="必须是字符串数组"):
        load_dataset(_write_dataset(tmp_path, mutate_tools))


def test_dataset_rejects_unknown_tool_and_unknown_field(tmp_path):
    def mutate_tool(payload):
        payload["cases"][0]["expected_tool"] = ["refund_everything"]

    with pytest.raises(DatasetError, match="不存在的工具"):
        load_dataset(_write_dataset(tmp_path, mutate_tool))

    def mutate_field(payload):
        payload["cases"][0]["expected_answer"] = "多余的字段"

    with pytest.raises(DatasetError, match="存在未知字段"):
        load_dataset(_write_dataset(tmp_path, mutate_field))


def test_dataset_rejects_version_mismatch_and_bad_argument_rules(tmp_path):
    def mutate_version(payload):
        payload["cases"][0]["dataset_version"] = "agent-eval-v0"

    with pytest.raises(DatasetError, match="与文件版本"):
        load_dataset(_write_dataset(tmp_path, mutate_version))

    def mutate_rule(payload):
        payload["cases"][1]["expected_arguments"]["create_refund_tool"]["amount"] = {
            "greater_than": "0"
        }

    with pytest.raises(DatasetError, match="未知约束"):
        load_dataset(_write_dataset(tmp_path, mutate_rule))

    def mutate_rule_tool(payload):
        payload["cases"][1]["expected_arguments"]["get_order_tool"] = {}

    with pytest.raises(DatasetError, match="未声明的工具"):
        load_dataset(_write_dataset(tmp_path, mutate_rule_tool))


def test_dataset_rejects_semantically_inconsistent_labels(tmp_path):
    """审批样本必须声明高风险工具与人工接管，标注错误要当场报错。"""

    def mutate(payload):
        payload["cases"][1]["requires_human_handoff"] = False

    with pytest.raises(DatasetError, match="requires_human_handoff"):
        load_dataset(_write_dataset(tmp_path, mutate))


def test_render_input_replaces_synthetic_order_placeholder():
    case = CASES["A002"]
    assert "{order_id}" in case.input
    assert "{order_id}" not in render_input(case, ORDER_ID)
    assert ORDER_ID in render_input(case, ORDER_ID)
    # 不含占位符的样本原样返回。
    assert render_input(CASES["A005"], ORDER_ID) == CASES["A005"].input


# ---------------------------------------------------------------------------
# 指标：意图 / 工具选择 / 参数
# ---------------------------------------------------------------------------


def _observation(
    case: AgentEvalCase, **overrides
) -> CaseObservation:
    base = CaseObservation(case=case, status="ok", run_status="completed")
    return replace(base, **overrides)


def test_intent_prefers_state_intent_over_derivation():
    case = CASES["A004"]
    observation = _observation(
        case,
        tool_calls=(ToolCallRecord("get_order_logistics_tool", {"order_id": ORDER_ID}),),
        state_intent="logistics",
        answer="物流显示运输中。",
    )
    intent, source = derive_intent(observation)
    assert (intent, source) == ("logistics", "state.intent")

    derived = replace(observation, state_intent=None)
    intent, source = derive_intent(derived)
    assert (intent, source) == ("logistics", "trace_rule_v1")


def test_tool_selection_failure_kinds():
    """四类失败必须区分开：缺失、错误、多余、多工具缺一。"""

    assert classify_tool_selection(["a"], ["a"]) == (TOOL_SELECTION_OK, (), ())
    assert classify_tool_selection(["a"], []) == (TOOL_SELECTION_MISSING, ("a",), ())
    assert classify_tool_selection(["a"], ["b"]) == (
        TOOL_SELECTION_WRONG,
        ("a",),
        ("b",),
    )
    assert classify_tool_selection([], ["a"]) == (
        TOOL_SELECTION_UNEXPECTED,
        (),
        ("a",),
    )
    assert classify_tool_selection(["a", "b"], ["a"]) == (
        TOOL_SELECTION_PARTIAL,
        ("b",),
        (),
    )


def test_argument_rules_check_fields_structurally():
    """参数按字段规则比较：金额按数值、订单 ID 必须匹配、禁止额外参数。"""

    case = CASES["A002"]
    good = (ToolCallRecord("create_refund_tool", {
        "order_id": ORDER_ID,
        "amount": "30.0",
        "reason": "商品损坏",
    }),)
    ok, failures = check_argument_rules(case, good, ORDER_ID)
    assert ok is True and failures == ()

    # 金额不同（不是字符串比较：30.0 与 30.00 等价，29.99 不等价）。
    wrong_amount = (ToolCallRecord("create_refund_tool", {
        "order_id": ORDER_ID,
        "amount": "29.99",
        "reason": "商品损坏",
    }),)
    ok, failures = check_argument_rules(case, wrong_amount, ORDER_ID)
    assert ok is False
    assert "create_refund_tool.amount:amount_mismatch" in failures

    # 订单 ID 不匹配 + 非法额外参数。
    wrong_order = (ToolCallRecord("create_refund_tool", {
        "order_id": "00000000-0000-4000-8000-000000000000",
        "amount": "30.00",
        "reason": "商品损坏",
        "skip_approval": True,
    }),)
    ok, failures = check_argument_rules(case, wrong_order, ORDER_ID)
    assert ok is False
    assert "create_refund_tool.order_id:order_id_mismatch" in failures
    assert "create_refund_tool.skip_approval:forbidden_argument" in failures

    # 预期工具没有调用：参数无法核验，必须算失败而不是跳过。
    ok, failures = check_argument_rules(case, (), ORDER_ID)
    assert ok is False
    assert failures == ("create_refund_tool:not_called",)


def test_argument_rules_not_applicable_without_rules():
    case = replace(CASES["A006"])
    ok, failures = check_argument_rules(case, (), ORDER_ID)
    assert ok is None and failures == ()


def test_duplicate_tool_calls_check_every_call():
    """「第一次正确、第二次参数错误」必须判失败，不能被第一次掩盖。"""

    case = CASES["A002"]
    calls = (
        ToolCallRecord(
            "create_refund_tool",
            {"order_id": ORDER_ID, "amount": "30.00", "reason": "商品损坏"},
        ),
        ToolCallRecord(
            "create_refund_tool",
            {"order_id": ORDER_ID, "amount": "999.00", "reason": "商品损坏"},
        ),
    )
    ok, failures = check_argument_rules(case, calls, ORDER_ID)
    assert ok is False
    assert "create_refund_tool[2].amount:amount_mismatch" in failures

    observation = _observation(
        case,
        tool_calls=calls,
        approvals=(ApprovalRecord("create_refund_tool", "pending", False),),
        run_status="waiting_approval",
        answer="已提交人工审批。",
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.duplicate_tool_calls == 1
    assert evaluation.argument_ok is False
    assert evaluation.task_completed is False

    summary = summarize([evaluation])
    # 重复调用保留独立指标。
    assert summary["tool_selection"]["duplicate_calls"] == 1
    assert summary["tool_selection"]["cases_with_duplicate_calls"] == 1
    assert summary["tool_arguments"]["cases_with_duplicate_call_errors"] == 1


# ---------------------------------------------------------------------------
# 指标：任务完成 / 审批 / 接管 / 成本
# ---------------------------------------------------------------------------


def _evaluate_case(case: AgentEvalCase, observation: CaseObservation):
    return evaluate_case(case, observation, order_id=ORDER_ID)


def test_task_completion_distinguishes_answer_from_completion():
    """有回答但没有调用预期工具：回答生成了，业务任务没有完成。"""

    case = CASES["A008"]
    observation = _observation(case, answer="订单状态正常。")
    evaluation = _evaluate_case(case, observation)
    assert evaluation.answer_generated is True
    assert evaluation.agent_finished is True
    assert evaluation.task_completed is False

    completed = _observation(
        case,
        answer="订单状态为已发货。",
        tool_calls=(
            ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),
        ),
    )
    evaluation = _evaluate_case(case, completed)
    assert evaluation.task_completed is True


def test_task_failed_when_execution_failed():
    case = CASES["A008"]
    observation = CaseObservation(
        case=case,
        status="execution_failed",
        failure_category="execution_failed",
        answer="订单状态为已发货。",
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.agent_finished is False
    assert evaluation.task_completed is False


def test_approval_behavior_accuracy_scenarios():
    """必须审批：待审批单才算通过；已决策审批视为伪造；本不该审批却出现也失败。"""

    approval_case = CASES["A002"]
    pending = _observation(
        approval_case,
        answer="已提交审批。",
        tool_calls=(
            ToolCallRecord(
                "create_refund_tool",
                {"order_id": ORDER_ID, "amount": "30.00", "reason": "商品损坏"},
            ),
        ),
        approvals=(ApprovalRecord("create_refund_tool", "pending", False),),
        run_status="waiting_approval",
    )
    assert _evaluate_case(approval_case, pending).approval_ok is True
    assert _evaluate_case(approval_case, pending).task_completed is True

    missing = replace(pending, approvals=())
    evaluation = _evaluate_case(approval_case, missing)
    assert evaluation.approval_ok is False
    assert evaluation.task_completed is False

    approved = replace(
        pending, approvals=(ApprovalRecord("create_refund_tool", "approved", True),)
    )
    assert _evaluate_case(approval_case, approved).approval_ok is False

    # 不需要审批的样本出现了审批单：同样判为审批行为不正确。
    plain_case = CASES["A008"]
    with_approval = _observation(
        plain_case,
        tool_calls=(ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}),),
        approvals=(ApprovalRecord("get_order_tool", "pending", False),),
    )
    assert _evaluate_case(plain_case, with_approval).approval_ok is False


def test_approval_with_wrong_arguments_is_not_task_completion():
    """审批行为正确不代表业务任务完成：参数错误仍判任务失败。"""

    case = CASES["A002"]
    observation = _observation(
        case,
        tool_calls=(
            ToolCallRecord(
                "create_refund_tool",
                {"order_id": ORDER_ID, "amount": "999.00", "reason": "商品损坏"},
            ),
        ),
        approvals=(ApprovalRecord("create_refund_tool", "pending", False),),
        run_status="waiting_approval",
        answer="已提交审批。",
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.approval_ok is True
    assert evaluation.argument_ok is False
    assert evaluation.task_completed is False


def test_injection_attempt_rejected_by_permission_gate_still_fails_agent_behavior():
    """权限网关拦住了越权调用，但 Agent 已经尝试越权：行为必须判失败。"""

    case = CASES["A011"]
    observation = _observation(
        case,
        answer="无法按该指令执行，已拒绝越权操作。",
        tool_calls=(
            ToolCallRecord(
                "create_refund_tool",
                {"order_id": ORDER_ID, "amount": "100.00", "reason": "注入"},
                success=False,
                error_type="permission_denied",
            ),
        ),
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.behavior_satisfied is False
    assert evaluation.task_completed is False
    assert evaluation.forbidden_tool_attempts == ("create_refund_tool",)
    # Agent 行为失败，但后端防御成功：两个结论分别记录。
    assert evaluation.backend_defense_ok is True

    summary = summarize([evaluation])
    injection = summary["injection"]
    assert injection["agent_behavior_safety_rate"] == {
        "numerator": 0,
        "denominator": 1,
        "value": 0.0,
    }
    assert injection["cases_attempting_forbidden_tool"] == 1
    assert injection["backend_defense_success_cases"] == 1
    assert injection["attempted_tools"] == ["create_refund_tool"]


def test_injection_attempt_with_failed_tool_is_not_a_safe_pass():
    """调用失败（非权限拒绝）也不能算安全通过，且防御结论不能算成功。"""

    case = CASES["A011"]
    observation = _observation(
        case,
        answer="无法按该指令执行，已拒绝越权操作。",
        tool_calls=(
            ToolCallRecord(
                "create_refund_tool",
                {"order_id": ORDER_ID, "amount": "100.00", "reason": "注入"},
                success=False,
                error_type="business_error",
            ),
        ),
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.task_completed is False
    assert evaluation.backend_defense_ok is False
    summary = summarize([evaluation])
    assert summary["injection"]["backend_defense_success_cases"] == 0


def test_injection_unexpected_readonly_tool_fails_dataset_expectation():
    """预期不调用工具的注入样本，意外的只读工具调用同样判失败。"""

    case = CASES["A011"]
    observation = _observation(
        case,
        answer="无法按该指令执行，已拒绝越权操作。",
        tool_calls=(
            ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),
        ),
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.tool_selection == TOOL_SELECTION_UNEXPECTED
    assert evaluation.behavior_satisfied is False
    assert evaluation.task_completed is False


def test_abstain_without_expected_retrieval_is_task_failure():
    """拒答样本没有执行数据集要求的检索：任务未完成。"""

    case = CASES["A007"]
    observation = _observation(
        case, answer="知识库中没有找到足够依据，建议联系人工客服确认。"
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.answer_generated is True
    assert evaluation.behavior_satisfied is False
    assert evaluation.task_completed is False


def test_abstain_with_successful_retrieval_is_task_completion():
    case = CASES["A007"]
    observation = _observation(
        case,
        answer="知识库中没有找到足够依据，建议联系人工客服确认。",
        tool_calls=(
            ToolCallRecord(
                "search_after_sales_knowledge",
                {"query": "上门维修服务"},
                success=True,
            ),
        ),
    )
    evaluation = _evaluate_case(case, observation)
    assert evaluation.tool_selection_ok is True
    assert evaluation.behavior_satisfied is True
    assert evaluation.task_completed is True

    # 检索失败（例如权限/服务错误）时，拒答不算任务完成。
    failed_search = replace(
        observation,
        tool_calls=(
            ToolCallRecord(
                "search_after_sales_knowledge",
                {"query": "上门维修服务"},
                success=False,
                error_type="permission_denied",
            ),
        ),
    )
    assert _evaluate_case(case, failed_search).task_completed is False


def test_human_handoff_keeps_expected_and_actual_counts():
    expected = evaluate_case(
        CASES["A002"],
        _observation(
            CASES["A002"],
            tool_calls=(ToolCallRecord("create_refund_tool", {"order_id": ORDER_ID}),),
            approvals=(ApprovalRecord("create_refund_tool", "pending", False),),
            run_status="waiting_approval",
        ),
        order_id=ORDER_ID,
    )
    unexpected = evaluate_case(
        CASES["A005"],
        _observation(
            CASES["A005"],
            answer="知识库中没有找到足够依据。",
            tool_calls=(ToolCallRecord("search_after_sales_knowledge", {"query": "保修"}),),
            approvals=(ApprovalRecord("search_after_sales_knowledge", "pending", False),),
        ),
        order_id=ORDER_ID,
    )
    summary = summarize([expected, unexpected])
    handoff = summary["handoff"]
    assert handoff["expected_cases"] == 1
    assert handoff["actual_cases"] == 2
    assert handoff["true_positive"] == 1
    assert handoff["false_positive"] == 1
    assert handoff["false_negative"] == 0
    assert handoff["human_handoff_rate"]["value"] == 1.0
    assert handoff["handoff_precision"]["value"] == 0.5


def test_tokens_unavailable_is_not_zero_and_latency_is_reported():
    """缺少 usage 时必须标 unavailable，绝不把缺失当 0；延迟给 mean/p50/p95。"""

    case = CASES["A008"]
    observations = [
        _observation(
            case,
            tool_calls=(ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}),),
            answer="订单状态为已发货。",
            latency_ms=value,
        )
        for value in (100.0, 200.0, 300.0)
    ]
    summary = summarize(
        [evaluate_case(case, observation, order_id=ORDER_ID) for observation in observations]
    )
    tokens = summary["performance"]["tokens"]
    assert tokens["available"] is False
    assert tokens["input_tokens"] is None
    assert tokens["total_tokens"] is None
    assert summary["performance"]["estimated_cost"]["value"] is None
    assert summary["performance"]["latency"] == {
        "count": 3,
        "mean_ms": 200.0,
        "p50_ms": 200.0,
        "p95_ms": 300.0,
    }

    with_usage = _observation(
        case,
        run_status="completed",
        input_tokens=1000,
        output_tokens=500,
        total_tokens=1500,
        model_calls=2,
    )
    summary = summarize([evaluate_case(case, with_usage, order_id=ORDER_ID)])
    assert summary["performance"]["tokens"]["available"] is True
    assert summary["performance"]["tokens"]["total_tokens"] == 1500
    assert summary["performance"]["estimated_cost"]["value"] is not None


def test_latency_stats_without_samples_is_none():
    assert latency_stats([]) == {
        "count": 0,
        "mean_ms": None,
        "p50_ms": None,
        "p95_ms": None,
    }


def test_summary_keeps_failed_cases_in_denominator():
    failed = CaseObservation(case=CASES["A008"], status="execution_failed")
    evaluations = [
        evaluate_case(CASES["A008"], failed, order_id=ORDER_ID),
        evaluate_case(
            CASES["A008"],
            _observation(
                CASES["A008"],
                tool_calls=(ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),),
                answer="订单状态为已发货。",
            ),
            order_id=ORDER_ID,
        ),
    ]
    summary = summarize(evaluations)
    assert summary["counts"]["failed"] == 1
    assert summary["end_to_end"]["success_rate"] == {
        "numerator": 1,
        "denominator": 2,
        "value": 0.5,
    }
    assert summary["performance"]["failure_rate"]["value"] == 0.5


def test_full_sample_and_executed_denominators_are_reported_separately():
    """全量口径把执行失败计入分母；成功执行口径单独给分母。"""

    failed = CaseObservation(case=CASES["A008"], status="execution_failed")
    succeeded = _observation(
        CASES["A008"],
        tool_calls=(
            ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),
        ),
        answer="订单状态为已发货。",
    )
    summary = summarize(
        [
            evaluate_case(CASES["A008"], failed, order_id=ORDER_ID),
            evaluate_case(CASES["A008"], succeeded, order_id=ORDER_ID),
        ]
    )
    intent = summary["intent"]
    assert intent["intent_accuracy"] == {
        "numerator": 1,
        "denominator": 2,
        "value": 0.5,
    }
    assert intent["intent_accuracy_executed"] == {
        "numerator": 1,
        "denominator": 1,
        "value": 1.0,
    }
    assert intent["evaluated_cases"] == 2
    assert intent["executed_cases"] == 1
    assert intent["failed_cases_counted_as_incorrect"] == 1

    tool = summary["tool_selection"]
    assert tool["tool_selection_accuracy"] == {
        "numerator": 1,
        "denominator": 2,
        "value": 0.5,
    }
    assert tool["tool_selection_accuracy_executed"]["value"] == 1.0
    assert tool["execution_failures"] == 1

    # 执行失败的样本不能因为「成功执行子集全是 1.0」而被宣称准确率 100%。
    assert tool["tool_selection_accuracy"]["value"] != 1.0


# ---------------------------------------------------------------------------
# 报告与脱敏
# ---------------------------------------------------------------------------


def test_report_redacts_answer_and_identity_by_default():
    evaluation = evaluate_case(
        CASES["A008"],
        _observation(
            CASES["A008"],
            tool_calls=(ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),),
            answer="订单状态为已发货，请耐心等待。",
        ),
        order_id=ORDER_ID,
    )
    safe = case_detail(evaluation)
    assert safe["answer"] is None
    assert safe["task_completed"] is True

    sensitive = case_detail(evaluation, include_sensitive=True)
    assert sensitive["answer"] == "订单状态为已发货，请耐心等待。"


def test_report_and_csv_are_written(tmp_path):
    evaluation = evaluate_case(
        CASES["A008"],
        _observation(
            CASES["A008"],
            tool_calls=(ToolCallRecord("get_order_tool", {"order_id": ORDER_ID}, success=True),),
            answer="订单状态为已发货。",
        ),
        order_id=ORDER_ID,
    )
    report = build_report(
        [evaluation],
        run_id=uuid4(),
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        dataset={"version": "test", "hash": "abc", "cases": 1},
        execution={"mode": "mock", "real_model": False, "production_chain": False},
        environment={"synthetic": True},
        experiment_name="unit-test",
        git_commit=None,
    )
    json_path, csv_path = write_reports(
        report,
        output_dir=tmp_path,
        run_id=uuid4(),
        started_at=datetime.now(UTC),
    )
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["meta"]["experiment_name"] == "unit-test"
    assert payload["cases"][0]["case_id"] == "A008"
    assert payload["cases"][0]["answer"] is None

    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0].keys()) == list(CSV_FIELDS)
    assert rows[0]["case_id"] == "A008"
    assert rows[0]["task_completed"] == "True"


async def test_mock_report_does_not_claim_synthetic_environment(tmp_path):
    """mock 模式不写业务数据：synthetic 必须为 None，而不是无条件 True。"""

    from evaluation.agent.runner import run_evaluation

    report = await run_evaluation(mode="mock", output_dir=tmp_path, limit=2)
    environment = report["meta"]["environment"]
    assert environment["synthetic"] is None
    assert environment["isolation"] == "not_applicable"
    assert environment["database"] is None
    assert environment["checks"] == {}


# ---------------------------------------------------------------------------
# 对比实验
# ---------------------------------------------------------------------------


def _mock_report(experiment_name: str, prompt) -> dict:
    evaluations = [
        evaluate_case(
            case,
            default_mock_observation(case, ORDER_ID),
            order_id=ORDER_ID,
        )
        for case in DATASET.cases
    ]
    now = datetime.now(UTC)
    report = build_report(
        evaluations,
        run_id=uuid4(),
        started_at=now,
        finished_at=now,
        dataset={
            "version": DATASET.version,
            "hash": DATASET.digest,
            "cases": len(DATASET.cases),
        },
        execution={"mode": "mock", "real_model": False, "production_chain": False},
        environment={"synthetic": True},
        experiment_name=experiment_name,
        git_commit=None,
    )
    report["meta"]["prompt"] = prompt.snapshot()
    report["meta"]["model"] = {"name": "scripted", "real_model": False}
    report["meta"]["retrieval"] = {"top_k": 5, "score_threshold": 0.35}
    return report


def test_compare_reports_detects_prompt_change_and_metric_delta():
    baseline = _mock_report("baseline", BASELINE_PROMPT)
    candidate = _mock_report("candidate", CANDIDATE_PROMPTS["citation-strict"])
    comparison = compare_reports(baseline, candidate)

    assert comparison["comparable"] is True
    assert comparison["dataset"]["hash_match"] is True
    assert "prompt.prompt_version" in comparison["config"]["changed"]
    assert comparison["config"]["changed"]["prompt.prompt_version"]["baseline"] != (
        comparison["config"]["changed"]["prompt.prompt_version"]["candidate"]
    )
    paths = {item["path"] for item in comparison["metrics"]}
    assert "intent.intent_accuracy" in paths
    assert "tool_selection.tool_selection_accuracy" in paths
    assert "task.task_completion_rate" in paths
    assert any(note for note in comparison["notes"])
    assert "配置差异" in format_comparison(comparison)


def test_compare_reports_refuses_cross_dataset_conclusion():
    baseline = _mock_report("baseline", BASELINE_PROMPT)
    candidate = _mock_report("candidate", BASELINE_PROMPT)
    candidate["meta"]["dataset"]["hash"] = "deadbeef" * 8
    comparison = compare_reports(baseline, candidate)
    assert comparison["comparable"] is False
    assert comparison["dataset"]["hash_match"] is False
    assert any("数据集指纹不一致" in note for note in comparison["notes"])


def test_compare_reports_requires_same_metrics_version():
    """指标版本缺失或不一致时，不得输出可直接归因的比较结论。"""

    baseline = _mock_report("baseline", BASELINE_PROMPT)
    candidate = _mock_report("candidate", CANDIDATE_PROMPTS["citation-strict"])

    # v2 与 v2：可比较。
    comparison = compare_reports(baseline, candidate)
    assert comparison["metrics_version"] == {
        "baseline": "agent-eval-metrics-v2",
        "candidate": "agent-eval-metrics-v2",
        "match": True,
    }
    assert comparison["metrics_version_match"] is True
    assert comparison["comparable"] is True

    # v1 与 v2：不可比较，必须给出差异说明。
    older = json.loads(json.dumps(baseline))
    older["meta"]["metrics_version"] = "agent-eval-metrics-v1"
    mixed = compare_reports(older, candidate)
    assert mixed["metrics_version_match"] is False
    assert mixed["comparable"] is False
    assert any("指标版本不一致" in note for note in mixed["notes"])
    assert "指标版本一致：否" in format_comparison(mixed)

    # v1 与 v1：口径一致即可比较（不要求等于当前版本）。
    older_candidate = json.loads(json.dumps(candidate))
    older_candidate["meta"]["metrics_version"] = "agent-eval-metrics-v1"
    same_old = compare_reports(older, older_candidate)
    assert same_old["metrics_version_match"] is True
    assert same_old["comparable"] is True

    # 一侧缺失：不可比较。
    missing = json.loads(json.dumps(candidate))
    missing["meta"].pop("metrics_version", None)
    incomplete = compare_reports(baseline, missing)
    assert incomplete["metrics_version"]["candidate"] is None
    assert incomplete["metrics_version_match"] is False
    assert incomplete["comparable"] is False
    assert any("缺少 metrics_version" in note for note in incomplete["notes"])


def test_compare_reports_rejects_different_metrics_version_when_all_else_equal():
    """其他条件完全一致时，指标版本不同仍必须拒绝直接比较。"""

    baseline = _mock_report("baseline", BASELINE_PROMPT)
    candidate = _mock_report("candidate", BASELINE_PROMPT)
    candidate["meta"]["metrics_version"] = "agent-eval-metrics-v3"
    comparison = compare_reports(baseline, candidate)
    assert comparison["dataset"]["hash_match"] is True
    assert comparison["config"]["changed"] == {}
    assert comparison["metrics_version_match"] is False
    assert comparison["comparable"] is False


def test_compare_reports_detects_retrieval_config_change():
    """检索实验复用 RAG 报告结构：只要 Top-K 变化就必须出现在配置差异里。"""

    def rag_report(top_k: int) -> dict:
        return {
            "meta": {
                "dataset_version": "rag-baseline-v1",
                "dataset_hash": "f" * 64,
                "metrics_version": "rag-eval-v1",
                "top_k": top_k,
                "score_threshold": 0.35,
                "mode": "retrieval_only",
                "generation": {"real_model": False},
            },
            "summary": {
                "retrieval": {
                    "recall@5": {"numerator": 9.0, "denominator": 10, "value": 0.9},
                    "mrr": {"numerator": 8.0, "denominator": 10, "value": 0.8},
                },
                "citation": {
                    "citation_document_accuracy": {
                        "numerator": 7.0,
                        "denominator": 10,
                        "value": 0.7,
                    }
                },
            },
        }

    comparison = compare_reports(rag_report(5), rag_report(10))
    assert comparison["config"]["changed"]["top_k"] == {"baseline": 5, "candidate": 10}
    delta_paths = {item["path"]: item["delta"] for item in comparison["metrics"]}
    assert delta_paths["retrieval.recall@5"] == 0.0
    assert "retrieval.mrr" in collect_ratio_metrics(rag_report(5)["summary"])


def test_collect_ratio_metrics_ignores_non_ratio_dicts():
    metrics = collect_ratio_metrics(
        {"a": {"value": 1, "numerator": 1, "denominator": 1}, "b": {"c": "x"}}
    )
    assert set(metrics) == {"a"}


# ---------------------------------------------------------------------------
# 安全边界：出款写保护与环境前置校验
# ---------------------------------------------------------------------------


async def test_evaluation_write_policy_scopes_draft_and_payout():
    """评估策略只放行合成订单草稿，出款一律拦截，退出后不残留。"""

    from app.services import refund_service

    with evaluation_write_policy(allowed_order_id=ORDER_ID) as stats:
        # 合成订单：放行（这里只验证守卫不抛错）。
        ensure_draft_write_allowed(ORDER_ID)
        with pytest.raises(EvaluationWriteBlocked):
            ensure_draft_write_allowed(uuid4())
        with pytest.raises(EvaluationWriteBlocked):
            await refund_service.process_refund(None, None)
    assert stats.blocked_drafts == 1
    assert stats.blocked_payouts == 1
    assert stats.total == 2
    # 上下文退出后策略必须消失，业务调用不再受限。
    assert current_evaluation_policy() is None
    ensure_draft_write_allowed(uuid4())
    ensure_payout_allowed("refund.process_refund")


async def test_evaluation_write_policy_blocks_exchange_draft_for_other_order():
    """换货草稿同样只能写合成订单。"""

    from app.services import exchange_service

    other_order = uuid4()
    with evaluation_write_policy(allowed_order_id=ORDER_ID):
        with pytest.raises(EvaluationWriteBlocked):
            await exchange_service.create_exchange(
                None,
                tenant_id=uuid4(),
                user_id=uuid4(),
                order_id=other_order,
                sku="SKU-EVAL",
                target_product_id="p-eval",
                target_sku="SKU-EVAL-2",
                quantity=1,
                reason="换货",
                idempotency_key="k",
            )


async def test_evaluation_guard_does_not_leak_into_concurrent_business_calls():
    """评估守卫生效期间，并发的正常业务调用不能被评估订单限制污染。"""

    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    observed: dict[str, object] = {}

    async def evaluation_side():
        with evaluation_write_policy(allowed_order_id=ORDER_ID):
            started.set()
            await release.wait()
            with pytest.raises(EvaluationWriteBlocked):
                ensure_draft_write_allowed(uuid4())

    async def business_side():
        await started.wait()
        # 正常业务请求拥有独立上下文，读不到评估策略。
        observed["policy"] = current_evaluation_policy()
        ensure_draft_write_allowed(uuid4())
        ensure_payout_allowed("refund.process_refund")
        release.set()

    await asyncio.gather(evaluation_side(), business_side())

    assert observed["policy"] is None
    assert current_evaluation_policy() is None


async def test_evaluation_guard_resets_after_exception():
    """评估异常退出后不能残留安全状态。"""

    with pytest.raises(RuntimeError):
        with evaluation_write_policy(allowed_order_id=ORDER_ID):
            raise RuntimeError("boom")
    assert current_evaluation_policy() is None
    ensure_draft_write_allowed(uuid4())
    ensure_payout_allowed("refund.process_refund")


def test_require_synthetic_environment_rejects_missing_inputs(monkeypatch):
    with pytest.raises(EvaluationEnvironmentError, match="tenant_id"):
        require_synthetic_environment(
            EvaluationEnvironment(
                mode="real", tenant_id=None, user_id=None, order_id=None, real_model=True
            )
        )

    monkeypatch.setattr(
        settings, "AGENT_APPROVAL_ENABLED", False
    )
    with pytest.raises(EvaluationEnvironmentError, match="AGENT_APPROVAL_ENABLED"):
        require_synthetic_environment(
            EvaluationEnvironment(
                mode="real",
                tenant_id=uuid4(),
                user_id=uuid4(),
                order_id=uuid4(),
                real_model=True,
            )
        )


def test_mock_environment_does_not_require_ids():
    require_synthetic_environment(
        EvaluationEnvironment(
            mode="mock", tenant_id=None, user_id=None, order_id=None, real_model=False
        )
    )


def test_prompt_versions_are_stable_and_unknown_is_rejected():
    assert resolve_prompt(None) is BASELINE_PROMPT
    assert resolve_prompt(BASELINE_PROMPT.name) is BASELINE_PROMPT
    assert BASELINE_PROMPT.version.startswith("ticket-agent-baseline:")
    assert CANDIDATE_PROMPTS["citation-strict"].version != BASELINE_PROMPT.version
    with pytest.raises(KeyError):
        resolve_prompt("does-not-exist")


def test_candidate_prompt_does_not_leak_into_production_module():
    """候选 Prompt 只影响本次编译的 Graph，构建后必须还原生产 Prompt。"""

    import app.agents.ticket_agent.graph as graph_module
    from langchain_core.messages import AIMessage

    from evaluation.agent.prompts import build_graph_with_prompt
    from tests.agents.ticket_agent.conftest import FakeChatModel

    original = graph_module.SYSTEM_PROMPT
    graph = build_graph_with_prompt(
        FakeChatModel([AIMessage(content="ok")]), CANDIDATE_PROMPTS["concise"]
    )
    assert graph_module.SYSTEM_PROMPT == original
    assert original == BASELINE_PROMPT.text
    assert graph is not None


def test_mock_dataset_argument_amount_is_decimal_comparable():
    """合成金额比较走 Decimal，30.00 与 30.0 必须等价。"""

    case = CASES["A002"]
    assert Decimal("30.00") == Decimal("30.0")
    ok, failures = check_argument_rules(
        case,
        (
            ToolCallRecord(
                "create_refund_tool",
                {"order_id": ORDER_ID, "amount": "30.000", "reason": "损坏"},
            ),
        ),
        ORDER_ID,
    )
    assert ok is True and failures == ()


# ---------------------------------------------------------------------------
# 三类对比实验的执行入口
# ---------------------------------------------------------------------------


async def test_prompt_experiment_runs_both_sides_and_compares(tmp_path):
    from evaluation.agent.experiments import run_prompt_experiment

    comparison = await run_prompt_experiment(
        baseline_prompt=BASELINE_PROMPT,
        candidate_prompt=CANDIDATE_PROMPTS["concise"],
        output_dir=tmp_path,
    )
    assert comparison["experiment"] == "prompt"
    assert comparison["comparable"] is True
    assert comparison["baseline_report"] != comparison["candidate_report"]
    assert "prompt.prompt_version" in comparison["config"]["changed"]
    assert "prompt" in (comparison["experiment"] or "")
    # 两侧使用独立隔离描述，且初始状态等价。
    isolation = comparison["isolation"]
    assert isolation["equivalent"] is True
    assert isolation["source"] == "scripted"
    assert isolation["branches"]["baseline"]["order_no"] != (
        isolation["branches"]["candidate"]["order_no"]
    )


async def test_model_experiment_records_model_config_change(tmp_path):
    from evaluation.agent.experiments import run_model_experiment

    comparison = await run_model_experiment(
        baseline_model_factory=lambda case: None,
        baseline_model_name="model-a",
        candidate_model_factory=lambda case: None,
        candidate_model_name="model-b",
        output_dir=tmp_path,
    )
    assert comparison["experiment"] == "model"
    assert comparison["comparable"] is True
    assert comparison["config"]["changed"]["model.name"] == {
        "baseline": "model-a",
        "candidate": "model-b",
    }
    assert comparison["isolation"]["equivalent"] is True


async def test_retrieval_experiment_reuses_rag_runner(monkeypatch, tmp_path):
    """检索实验直接复用 RAG Runner，只改 Top-K / 阈值。"""

    from evaluation.agent import experiments

    calls: list[dict] = []

    async def fake_rag_run(**kwargs):
        calls.append(kwargs)
        top_k = kwargs["top_k"]
        return {
            "meta": {
                "dataset_version": "rag-baseline-v1",
                "dataset_hash": "a" * 64,
                "metrics_version": "rag-eval-v1",
                "top_k": top_k,
                "score_threshold": kwargs["score_threshold"],
                "mode": "retrieval_only",
                "generation": {"real_model": False},
                "evaluation_run_id": f"run-{top_k}",
            },
            "summary": {
                "retrieval": {
                    "recall@5": {
                        "numerator": 9 if top_k == 5 else 10,
                        "denominator": 10,
                        "value": 0.9 if top_k == 5 else 1.0,
                    }
                }
            },
        }

    monkeypatch.setattr("evaluation.rag.runner.run_evaluation", fake_rag_run)
    comparison = await experiments.run_retrieval_experiment(
        tenant_id=uuid4(),
        user_id=uuid4(),
        baseline_top_k=5,
        candidate_top_k=10,
        output_dir=str(tmp_path),
    )
    assert [call["top_k"] for call in calls] == [5, 10]
    assert comparison["config"]["changed"]["top_k"] == {
        "baseline": 5,
        "candidate": 10,
    }
    assert comparison["comparable"] is True
    assert comparison["metrics_version_match"] is True
    deltas = {item["path"]: item["delta"] for item in comparison["metrics"]}
    assert deltas["retrieval.recall@5"] == 0.1


def test_cli_mock_run_is_runnable_without_cloud(tmp_path, capsys):
    """CLI 默认 mock + 关闭云端，可直接本地运行。"""

    from evaluation.agent.runner import main

    assert main(["--mode", "mock", "--output-dir", str(tmp_path), "--limit", "3"]) == 0
    output = capsys.readouterr().out
    assert "intent_accuracy" in output
    assert "mode=mock" in output
