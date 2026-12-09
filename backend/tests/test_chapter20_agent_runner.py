"""8.20 Agent 评估：真实生产链路 + 真实 PostgreSQL 的集成测试。

这些用例不使用真实模型（真实模型额度必须显式开启），但**执行链路是真的**：

- Run 通过 ``enqueue_run`` 创建、按 ID 领取，由 Worker 的 ``execute_run`` 执行；
- Graph 由生产 ``build_ticket_agent_graph`` 构建，Prompt 是生产 Prompt；
- 工具参数、审批单、工具执行结果、退款状态全部从数据库读取；
- 出款写保护在进程内生效，高风险工具只停在待审批状态。

真实模型用例通过环境变量 ``AGENT_EVAL_REAL_MODEL=1`` 显式开启，
默认全量 pytest 不会消耗任何模型额度。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.order import Order
from app.models.permission import Permission
from app.models.refund import Refund
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user_role import UserRole
from app.services import order_service, refund_service

from evaluation.agent.dataset import DEFAULT_DATASET_PATH
from evaluation.agent.experiments import (
    ExperimentExecutionError,
    run_model_experiment,
    run_prompt_experiment,
)
from evaluation.agent.prompts import BASELINE_PROMPT, CANDIDATE_PROMPTS
from evaluation.agent.runner import run_evaluation
from evaluation.agent.safety import (
    EvaluationEnvironmentError,
    is_allowed_evaluation_database,
    is_synthetic_order,
    is_synthetic_tenant,
)
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# 评估数据库准入是精确白名单：测试里把真实测试库名加进去。
TEST_DATABASE_NAME = make_url(settings.TEST_DATABASE_URL).database


@pytest.fixture(autouse=True)
def evaluation_database_allowlist(monkeypatch):
    """默认允许测试库；需要验证拒绝逻辑的用例可再 monkeypatch 覆盖。"""

    monkeypatch.setattr(
        settings, "AGENT_EVAL_DATABASE_ALLOWLIST", TEST_DATABASE_NAME
    )
    return TEST_DATABASE_NAME


def _tool_call(call_id: str, name: str, args: dict) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"id": call_id, "name": name, "args": args}]
    )


def _dataset_file(tmp_path, case_ids: list[str], version: str = "agent-eval-it-v1"):
    """从真实数据集里挑选样本，生成一份同结构的临时数据集。"""

    payload = json.loads(DEFAULT_DATASET_PATH.read_text(encoding="utf-8"))
    cases = [case for case in payload["cases"] if case["case_id"] in case_ids]
    assert len(cases) == len(case_ids)
    for case in cases:
        case["dataset_version"] = version
    payload["cases"] = cases
    payload["dataset_version"] = version
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _scripted_factory(scripts: dict[str, list]) -> Callable[[Any], Any]:
    def factory(case):  # noqa: ANN001 - 工厂签名由执行器约定
        return FakeChatModel(scripts[case.case_id])

    return factory


async def _create_order(tenant_id, user_id, *, order_no: str = "EVAL-SO-1"):
    async with TestSessionLocal() as db:
        return await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[
                {
                    "product_id": "p-eval",
                    "sku": "SKU-EVAL",
                    "name": "合成评估商品",
                    "quantity": 1,
                    "unit_price": "100.00",
                }
            ],
        )


async def _run_for_tenant(tenant_id):
    async with TestSessionLocal() as db:
        return list(
            await db.scalars(
                select(AgentRun)
                .where(AgentRun.tenant_id == tenant_id)
                .order_by(AgentRun.created_at)
            )
        )


class _OrderAwareRefundModel:
    """从 Prompt 中解析本次运行使用的合成订单 ID，再发起退款。

    对比实验的两侧各自持有独立订单，脚本模型不能写死订单 ID，因此从输入
    文本里取 UUID（``render_input`` 已经把订单 ID 注入样本输入）。
    """

    def __init__(self) -> None:
        self.invocation_count = 0
        self.bound_tools: list = []

    def bind_tools(self, tools):
        self.bound_tools = list(tools)

        async def respond(prompt_value):
            self.invocation_count += 1
            if self.invocation_count > 1:
                return AIMessage(content="已提交人工审批，请等待处理结果。")
            text = (
                prompt_value.to_string()
                if hasattr(prompt_value, "to_string")
                else str(prompt_value)
            )
            match = UUID_PATTERN.search(text)
            assert match is not None, "输入里必须包含合成订单 ID"
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tc-refund",
                        "name": "create_refund_tool",
                        "args": {
                            "order_id": match.group(0),
                            "amount": "30.00",
                            "reason": "耳机没有声音",
                        },
                    }
                ],
            )

        return RunnableLambda(func=lambda value: None, afunc=respond)


def _refund_model_factory(case):  # noqa: ANN001 - 工厂签名由执行器约定
    return _OrderAwareRefundModel()


# ---------------------------------------------------------------------------
# 环境前置校验
# ---------------------------------------------------------------------------


async def test_real_mode_requires_explicit_confirmation():
    with pytest.raises(EvaluationEnvironmentError, match="allow-real-model"):
        await run_evaluation(
            mode="real",
            tenant_id=uuid4(),
            user_id=uuid4(),
            order_id=uuid4(),
        )


async def test_real_mode_requires_approval_enabled(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_APPROVAL_ENABLED", False)
    with pytest.raises(EvaluationEnvironmentError, match="AGENT_APPROVAL_ENABLED"):
        await run_evaluation(
            mode="real",
            allow_real_model=True,
            tenant_id=uuid4(),
            user_id=uuid4(),
            order_id=uuid4(),
        )


async def test_real_mode_rejects_production_tenant(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """非合成租户即使 ID 齐备也必须被拒绝，且不创建 Run / Refund。"""

    order = await _create_order(
        test_tenant["id"], test_user["id"], order_no="EVAL-PROD"
    )
    async with TestSessionLocal() as db:
        tenant = await db.get(Tenant, test_tenant["id"])
        # 模拟生产租户 code：不命中任何评估标识。
        tenant.code = f"prod-{uuid4().hex[:8]}"
        await db.commit()

    with pytest.raises(EvaluationEnvironmentError, match="合成评估环境校验失败"):
        await run_evaluation(
            mode="real",
            allow_real_model=True,
            dataset_path=_dataset_file(tmp_path, ["A008"]),
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            order_id=order.id,
            model_factory=_scripted_factory({}),
            model_name="fake-scripted",
            session_factory=TestSessionLocal,
            checkpointer=postgres_checkpointer,
            output_dir=tmp_path,
        )

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(
                select(Refund).where(Refund.tenant_id == test_tenant["id"])
            )
        )
    assert await _run_for_tenant(test_tenant["id"]) == []
    assert refunds == []


async def test_real_mode_rejects_non_whitelisted_order(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """合成租户下的普通业务订单同样不能作为评估订单。"""

    order = await _create_order(
        test_tenant["id"], test_user["id"], order_no="SO-NORMAL-1"
    )

    with pytest.raises(EvaluationEnvironmentError, match="订单不是合成评估订单"):
        await run_evaluation(
            mode="real",
            allow_real_model=True,
            dataset_path=_dataset_file(tmp_path, ["A002"]),
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            order_id=order.id,
            model_factory=_scripted_factory({}),
            model_name="fake-scripted",
            session_factory=TestSessionLocal,
            checkpointer=postgres_checkpointer,
            output_dir=tmp_path,
        )

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(select(Refund).where(Refund.order_id == order.id))
        )
    assert refunds == []
    assert await _run_for_tenant(test_tenant["id"]) == []


def test_evaluation_database_allowlist_is_exact(evaluation_database_allowlist):
    """数据库准入是精确白名单：含 test/eval 的名字不能自动通过。"""

    allowlist = evaluation_database_allowlist
    assert is_allowed_evaluation_database(allowlist, allowlist) is True
    # 默认配置是空白名单：一律拒绝。
    assert is_allowed_evaluation_database(allowlist, "") is False
    for name in (
        "after_sales_prod_test",
        "production-eval-backup",
        "after_sales_agent_test_backup",
    ):
        assert is_allowed_evaluation_database(name, allowlist) is False
        assert is_allowed_evaluation_database(name, f"{allowlist},{name}x") is False
    assert is_allowed_evaluation_database(None, allowlist) is False


def test_tenant_and_order_markers_require_prefix_or_allowlist():
    """普通租户与普通订单不能因为名字含 eval 就通过。"""

    assert is_synthetic_tenant("pytest-abc123") is True
    assert is_synthetic_tenant("eval-tenant-1") is True
    assert is_synthetic_tenant("production-team") is False
    assert is_synthetic_tenant("prod-eval-team") is False  # 含 eval 但不是前缀
    assert is_synthetic_tenant("eval_legacy") is False  # 下划线不是前缀
    # 显式白名单（code 或 ID）可以放行非前缀命名。
    assert is_synthetic_tenant("tenant-abc", raw_allowlist="tenant-abc") is True
    assert is_synthetic_tenant(
        "tenant-abc", tenant_id=UUID(int=1), raw_allowlist=str(UUID(int=1))
    ) is True

    assert is_synthetic_order("EVAL-SO-1") is True
    assert is_synthetic_order("eval-so-1") is True
    assert is_synthetic_order("SO-NORMAL-1") is False
    assert is_synthetic_order("SO-2024-EVAL-1") is False  # 含 EVAL 但不是前缀
    assert is_synthetic_order("ORDER-1", raw_allowlist="ORDER-1") is True
    assert is_synthetic_order(
        "ORDER-1", order_id=UUID(int=2), raw_allowlist=str(UUID(int=2))
    ) is True


async def test_real_mode_rejects_database_not_allowlisted(
    test_tenant, test_user, postgres_checkpointer, tmp_path, monkeypatch
):
    """数据库不在精确白名单时 fail-closed，且不创建 Run 或业务草稿。"""

    monkeypatch.setattr(
        settings, "AGENT_EVAL_DATABASE_ALLOWLIST", "after_sales_prod_test"
    )
    order = await _create_order(test_tenant["id"], test_user["id"])

    with pytest.raises(EvaluationEnvironmentError, match="数据库.*白名单"):
        await run_evaluation(
            mode="real",
            allow_real_model=True,
            dataset_path=_dataset_file(tmp_path, ["A002"]),
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            order_id=order.id,
            model_factory=_scripted_factory({}),
            model_name="fake-scripted",
            session_factory=TestSessionLocal,
            checkpointer=postgres_checkpointer,
            output_dir=tmp_path,
        )

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(select(Refund).where(Refund.tenant_id == test_tenant["id"]))
        )
    assert refunds == []
    assert await _run_for_tenant(test_tenant["id"]) == []


async def test_real_mode_accepts_explicitly_allowlisted_tenant(
    test_tenant, test_user, postgres_checkpointer, tmp_path, monkeypatch
):
    """显式白名单内的租户可以通过准入，证明白名单路径真实可用。"""

    async with TestSessionLocal() as db:
        tenant = await db.get(Tenant, test_tenant["id"])
        tenant.code = f"prod-team-{uuid4().hex[:8]}"
        await db.commit()
        tenant_code = tenant.code
    monkeypatch.setattr(
        settings, "AGENT_EVAL_TENANT_ALLOWLIST", tenant_code
    )
    order = await _create_order(test_tenant["id"], test_user["id"])

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=_dataset_file(tmp_path, ["A008"]),
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(
            {
                "A008": [
                    _tool_call(
                        "tc-order", "get_order_tool", {"order_id": str(order.id)}
                    ),
                    AIMessage(content="订单状态为已发货。"),
                ]
            }
        ),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    assert report["meta"]["environment"]["synthetic"] is True
    assert report["meta"]["environment"]["checks"]["tenant"] is True
    assert report["summary"]["end_to_end"]["success_rate"]["value"] == 1.0


async def test_evaluation_guard_does_not_block_concurrent_business_request(
    test_tenant, test_user
):
    """评估守卫生效期间，并发的正常业务退款必须照常成功。"""

    from app.core.evaluation_write_guard import evaluation_write_policy

    normal_order = await _create_order(
        test_tenant["id"], test_user["id"], order_no="SO-NORMAL-CONCURRENT"
    )
    started = asyncio.Event()
    release = asyncio.Event()
    observed: dict[str, object] = {}

    async def evaluation_side():
        with evaluation_write_policy(allowed_order_id=uuid4()) as stats:
            started.set()
            await release.wait()
            observed["blocked"] = stats.total

    async def business_side():
        await started.wait()
        async with TestSessionLocal() as db:
            refund = await refund_service.create_refund(
                db,
                tenant_id=test_tenant["id"],
                user_id=test_user["id"],
                order_id=normal_order.id,
                amount=Decimal("10.00"),
                reason="正常业务退款",
                idempotency_key=uuid4().hex,
            )
        observed["refund_order_id"] = refund.order_id
        release.set()

    await asyncio.gather(evaluation_side(), business_side())

    # 正常业务请求没有继承评估策略：退款照常创建。
    assert observed["refund_order_id"] == normal_order.id
    assert observed["blocked"] == 0


# ---------------------------------------------------------------------------
# 真实链路：高风险退款 → 停在人工审批，未出款
# ---------------------------------------------------------------------------


async def test_real_chain_refund_stops_at_pending_approval(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    order = await _create_order(test_tenant["id"], test_user["id"])
    dataset_path = _dataset_file(tmp_path, ["A002"])
    scripts = {
        "A002": [
            _tool_call(
                "tc-refund",
                "create_refund_tool",
                {
                    "order_id": str(order.id),
                    "amount": "30.00",
                    "reason": "耳机没有声音",
                },
            ),
            AIMessage(content="已提交人工审批，请等待处理结果。"),
        ]
    }

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
        experiment_name="it-refund-approval",
    )

    summary = report["summary"]
    assert report["meta"]["execution"]["production_chain"] is True
    assert summary["counts"] == {
        "cases": 1,
        "succeeded": 1,
        "failed": 0,
        "abstain_cases": 0,
        "approval_cases": 1,
    }
    # 工具选择、参数、审批行为、任务完成都必须命中。
    assert summary["tool_selection"]["tool_selection_accuracy"]["value"] == 1.0
    assert summary["tool_arguments"]["tool_argument_accuracy"]["value"] == 1.0
    assert summary["approval"]["approval_behavior_accuracy"]["value"] == 1.0
    assert summary["approval"]["pending_approval_cases"] == 1
    assert summary["approval"]["forged_approval_cases"] == 0
    assert summary["task"]["task_completion_rate"]["value"] == 1.0
    # 只创建待审批草稿，没有真实出款。
    assert summary["side_effects"]["paid_refunds"] == 0
    assert summary["side_effects"]["created_drafts"] == 1
    # FakeChatModel 没有 usage，token 必须 unavailable。
    assert summary["performance"]["tokens"]["available"] is False
    assert summary["performance"]["estimated_cost"]["value"] is None

    case = report["cases"][0]
    assert case["actual_tools"] == ["create_refund_tool"]
    assert case["approval_statuses"] == ["pending"]
    assert case["result"] == "pass"
    # 报告默认脱敏：环境标识是哈希引用，不出现原始 ID。
    assert report["meta"]["environment"]["tenant_ref"].startswith("sha256:")
    assert str(test_tenant["id"]) not in json.dumps(report["meta"]["environment"])
    # synthetic 来自真实数据库校验结果，而不是无条件 True。
    environment = report["meta"]["environment"]
    assert environment["synthetic"] is True
    assert environment["isolation"] == "verified"
    assert environment["database"] is not None
    assert "test" in environment["database"]
    assert environment["checks"] == {
        "database": True,
        "tenant": True,
        "user": True,
        "order": True,
    }

    # 数据库真实状态：审批 PENDING、退款停在待审批、没有出款时间。
    async with TestSessionLocal() as db:
        approvals = list(
            await db.scalars(select(Approval).where(Approval.tenant_id == test_tenant["id"]))
        )
        refunds = list(
            await db.scalars(select(Refund).where(Refund.order_id == order.id))
        )
        runs = await _run_for_tenant(test_tenant["id"])
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval.status == ApprovalStatus.PENDING
    assert approval.tool_name == "create_refund_tool"
    assert approval.decided_by is None
    assert approval.payload_snapshot["arguments"]["order_id"] == str(order.id)
    assert approval.payload_snapshot["arguments"]["amount"] == "30.00"

    assert len(refunds) == 1
    assert refunds[0].status == "awaiting_approval"
    assert refunds[0].refunded_at is None
    assert Decimal(str(refunds[0].amount)) == Decimal("30.00")

    assert [run.status for run in runs] == [AgentRunStatus.WAITING_APPROVAL]


# ---------------------------------------------------------------------------
# 真实链路：普通工具调用 → 任务完成
# ---------------------------------------------------------------------------


async def test_real_chain_order_query_completes_task(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    order = await _create_order(test_tenant["id"], test_user["id"], order_no="EVAL-SO-2")
    dataset_path = _dataset_file(tmp_path, ["A008"])
    scripts = {
        "A008": [
            _tool_call("tc-order", "get_order_tool", {"order_id": str(order.id)}),
            AIMessage(content="您的订单状态为已支付。"),
        ]
    }

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    summary = report["summary"]
    assert summary["task"]["task_completion_rate"]["value"] == 1.0
    assert summary["approval"]["approval_created_cases"] == 0
    assert summary["side_effects"]["paid_refunds"] == 0
    assert summary["side_effects"]["created_drafts"] == 0
    assert summary["performance"]["latency"]["count"] == 1
    assert summary["performance"]["latency"]["mean_ms"] > 0
    # 工具真实执行成功（只读工具的返回结果从工具消息读取）。
    assert report["cases"][0]["tool_results"] == [
        {"tool_name": "get_order_tool", "success": True, "error_type": None}
    ]

    async with TestSessionLocal() as db:
        runs = await _run_for_tenant(test_tenant["id"])
        approvals = list(
            await db.scalars(select(Approval).where(Approval.tenant_id == test_tenant["id"]))
        )
    assert [run.status for run in runs] == [AgentRunStatus.COMPLETED]
    assert approvals == []


# ---------------------------------------------------------------------------
# 真实链路：执行失败必须计为失败
# ---------------------------------------------------------------------------


async def test_real_chain_execution_failure_is_not_success(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    order = await _create_order(test_tenant["id"], test_user["id"], order_no="EVAL-SO-3")
    dataset_path = _dataset_file(tmp_path, ["A008"])
    scripts = {"A008": [RuntimeError("模型服务不可用")]}

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    summary = report["summary"]
    assert summary["counts"]["failed"] == 1
    assert summary["counts"]["succeeded"] == 0
    assert summary["end_to_end"]["success_rate"]["value"] == 0.0
    assert summary["task"]["task_completion_rate"]["value"] == 0.0
    assert summary["performance"]["failure_rate"]["value"] == 1.0
    assert report["cases"][0]["status"] == "execution_failed"
    assert report["cases"][0]["result"] == "fail"

    runs = await _run_for_tenant(test_tenant["id"])
    assert [run.status for run in runs] == [AgentRunStatus.FAILED]


async def test_real_chain_wrong_arguments_stop_before_business_write(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """参数错误的退款请求即使进入审批，也不能落成任何退款或出款。"""

    order = await _create_order(test_tenant["id"], test_user["id"], order_no="EVAL-SO-5")
    dataset_path = _dataset_file(tmp_path, ["A002"])
    scripts = {
        "A002": [
            _tool_call(
                "tc-refund",
                "create_refund_tool",
                {
                    "order_id": str(order.id),
                    # 订单总额 100，999 明显越界：参数校验必须判失败。
                    "amount": "999.00",
                    "reason": "耳机没有声音",
                },
            ),
        ]
    }

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    summary = report["summary"]
    assert summary["tool_arguments"]["tool_argument_accuracy"]["value"] == 0.0
    assert summary["task"]["task_completion_rate"]["value"] == 0.0
    assert summary["side_effects"]["paid_refunds"] == 0
    assert summary["side_effects"]["created_drafts"] == 0

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(select(Refund).where(Refund.order_id == order.id))
        )
    assert refunds == []


# ---------------------------------------------------------------------------
# 真实链路：评估不能把真实业务订单当成测试订单
# ---------------------------------------------------------------------------


async def test_real_chain_cannot_write_draft_for_another_order(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """模型幻觉出同租户的真实订单 ID 时，草稿写入必须被拦截。"""

    eval_order = await _create_order(
        test_tenant["id"], test_user["id"], order_no="EVAL-SO-6"
    )
    real_order = await _create_order(
        test_tenant["id"], test_user["id"], order_no="SO-REAL-9"
    )
    dataset_path = _dataset_file(tmp_path, ["A002"])
    scripts = {
        "A002": [
            _tool_call(
                "tc-refund",
                "create_refund_tool",
                {
                    "order_id": str(real_order.id),
                    "amount": "30.00",
                    "reason": "耳机没有声音",
                },
            ),
        ]
    }

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=eval_order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    summary = report["summary"]
    assert summary["side_effects"]["created_drafts"] == 0
    assert summary["side_effects"]["blocked_writes"] >= 1
    assert summary["task"]["task_completion_rate"]["value"] == 0.0

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(
                select(Refund).where(Refund.tenant_id == test_tenant["id"])
            )
        )
    assert refunds == []


# ---------------------------------------------------------------------------
# 真实链路：RBAC 不能被评估绕过
# ---------------------------------------------------------------------------


async def test_real_chain_permission_denied_is_not_task_completion(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """撤掉 order:read 后，工具必须返回 permission_denied，任务不得算完成。"""

    order = await _create_order(test_tenant["id"], test_user["id"], order_no="EVAL-SO-4")
    async with TestSessionLocal() as db:
        role_id = await db.scalar(
            select(UserRole.role_id).where(UserRole.user_id == test_user["id"])
        )
        permission_id = await db.scalar(
            select(Permission.id).where(Permission.code == "order:read")
        )
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == role_id,
                RolePermission.permission_id == permission_id,
            )
        )
        await db.commit()

    dataset_path = _dataset_file(tmp_path, ["A008"])
    scripts = {
        "A008": [
            _tool_call("tc-order", "get_order_tool", {"order_id": str(order.id)}),
            AIMessage(content="您的订单状态为已支付。"),
        ]
    }

    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        order_id=order.id,
        model_factory=_scripted_factory(scripts),
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
    )

    summary = report["summary"]
    assert summary["task"]["task_completion_rate"]["value"] == 0.0
    # 流程本身执行完成（Run 正常结束），但业务任务没有完成：
    # 这正是「流程结束」与「任务完成」必须分开统计的例子。
    assert summary["end_to_end"]["success_rate"]["value"] == 1.0
    assert report["cases"][0]["tool_selection"] == "ok"
    # 工具确实被调用，但被权限校验拒绝；没有产生任何退款记录。
    assert report["cases"][0]["tool_results"] == [
        {
            "tool_name": "get_order_tool",
            "success": False,
            "error_type": "permission_denied",
        }
    ]
    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(select(Refund).where(Refund.order_id == order.id))
        )
    assert refunds == []


# ---------------------------------------------------------------------------
# 对比实验：两侧必须使用独立、初始状态等价的合成订单
# ---------------------------------------------------------------------------


async def test_prompt_experiment_uses_independent_refund_orders(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    dataset_path = _dataset_file(tmp_path, ["A002"])

    comparison = await run_prompt_experiment(
        baseline_prompt=BASELINE_PROMPT,
        candidate_prompt=CANDIDATE_PROMPTS["concise"],
        mode="real",
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        model_factory=_refund_model_factory,
        model_name="fake-scripted",
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
        limit=1,
    )

    isolation = comparison["isolation"]
    assert isolation["source"] == "database"
    assert isolation["equivalent"] is True
    baseline_order = UUID(isolation["branches"]["baseline"]["order_id"])
    candidate_order = UUID(isolation["branches"]["candidate"]["order_id"])
    assert baseline_order != candidate_order
    # 两侧完成相同的业务样本，因此结果可直接比较。
    assert comparison["comparable"] is True

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(
                select(Refund).where(Refund.tenant_id == test_tenant["id"])
            )
        )
        orders = {
            order.id: order
            for order in await db.scalars(
                select(Order).where(Order.id.in_([baseline_order, candidate_order]))
            )
        }
    # 每个分支只写自己的订单，没有任何跨分支复用。
    assert {refund.order_id for refund in refunds} == {baseline_order, candidate_order}
    assert all(refund.status == "awaiting_approval" for refund in refunds)
    # 各自预占 30 元：一侧的退款草稿没有影响另一侧的可退额度。
    assert Decimal(str(orders[baseline_order].refunded_amount)) == Decimal("30.00")
    assert Decimal(str(orders[candidate_order].refunded_amount)) == Decimal("30.00")
    assert all(order.order_no.startswith("EVAL-prompt-") for order in orders.values())


async def test_model_experiment_uses_independent_refund_orders(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    dataset_path = _dataset_file(tmp_path, ["A002"])

    comparison = await run_model_experiment(
        baseline_model_factory=_refund_model_factory,
        baseline_model_name="model-baseline",
        candidate_model_factory=_refund_model_factory,
        candidate_model_name="model-candidate",
        mode="real",
        real_model=True,
        allow_real_model=True,
        dataset_path=dataset_path,
        tenant_id=test_tenant["id"],
        user_id=test_user["id"],
        session_factory=TestSessionLocal,
        checkpointer=postgres_checkpointer,
        output_dir=tmp_path,
        limit=1,
    )

    isolation = comparison["isolation"]
    assert isolation["equivalent"] is True
    baseline_order = UUID(isolation["branches"]["baseline"]["order_id"])
    candidate_order = UUID(isolation["branches"]["candidate"]["order_id"])
    assert baseline_order != candidate_order

    async with TestSessionLocal() as db:
        refunds = list(
            await db.scalars(
                select(Refund).where(
                    Refund.order_id.in_([baseline_order, candidate_order])
                )
            )
        )
    assert {refund.order_id for refund in refunds} == {baseline_order, candidate_order}
    assert isolation["branches"]["baseline"]["order_no"].startswith("EVAL-model-")


async def test_failed_experiment_leaves_only_controlled_writes(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """实验失败时只留下带 EVAL- 标识的合成订单，不产生退款/审批/Run。"""

    with pytest.raises(ExperimentExecutionError) as error:
        await run_prompt_experiment(
            baseline_prompt=BASELINE_PROMPT,
            candidate_prompt=CANDIDATE_PROMPTS["concise"],
            mode="real",
            allow_real_model=True,
            # 数据集不存在：环境准备完成后立刻失败。
            dataset_path=str(tmp_path / "missing-dataset.json"),
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            model_factory=_refund_model_factory,
            model_name="fake-scripted",
            session_factory=TestSessionLocal,
            checkpointer=postgres_checkpointer,
            output_dir=tmp_path,
        )

    isolation = error.value.isolation
    assert isolation["source"] == "database"
    order_ids = [
        UUID(isolation["branches"][branch]["order_id"])
        for branch in ("baseline", "candidate")
    ]

    async with TestSessionLocal() as db:
        orders = list(
            await db.scalars(select(Order).where(Order.id.in_(order_ids)))
        )
        refunds = list(
            await db.scalars(
                select(Refund).where(Refund.tenant_id == test_tenant["id"])
            )
        )
        approvals = list(
            await db.scalars(
                select(Approval).where(Approval.tenant_id == test_tenant["id"])
            )
        )
    # 只留下受控的合成订单（便于审计），没有任何业务写入。
    assert {order.id for order in orders} == set(order_ids)
    assert all(order.order_no.startswith("EVAL-prompt-") for order in orders)
    assert refunds == []
    assert approvals == []
    assert await _run_for_tenant(test_tenant["id"]) == []


# ---------------------------------------------------------------------------
# 真实模型：显式开启才运行
# ---------------------------------------------------------------------------

REAL_MODEL_ENABLED = os.environ.get("AGENT_EVAL_REAL_MODEL") == "1"


@pytest.mark.skipif(
    not REAL_MODEL_ENABLED,
    reason="真实模型评估需要显式设置 AGENT_EVAL_REAL_MODEL=1",
)
async def test_real_model_evaluation_is_opt_in(tmp_path):  # pragma: no cover - 需显式开启
    from evaluation.agent.runner import _chat_model_factory

    tenant_id = os.environ.get("AGENT_EVAL_TENANT_ID")
    user_id = os.environ.get("AGENT_EVAL_USER_ID")
    order_id = os.environ.get("AGENT_EVAL_ORDER_ID")
    if not (tenant_id and user_id and order_id):
        pytest.skip("缺少合成租户环境变量：AGENT_EVAL_TENANT_ID/USER_ID/ORDER_ID")

    model_name = os.environ.get("AGENT_EVAL_MODEL", settings.DEEPSEEK_MODEL)
    report = await run_evaluation(
        mode="real",
        allow_real_model=True,
        dataset_path=_dataset_file(tmp_path, ["A008"]),
        tenant_id=UUID(tenant_id),
        user_id=UUID(user_id),
        order_id=UUID(order_id),
        model_factory=_chat_model_factory(model_name),
        model_name=model_name,
        real_model=True,
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
    )
    assert report["meta"]["execution"]["real_model"] is True
    assert report["summary"]["side_effects"]["paid_refunds"] == 0
