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

import json
import os
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import delete, select

from app.core.config import settings
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.permission import Permission
from app.models.refund import Refund
from app.models.role_permission import RolePermission
from app.models.user_role import UserRole
from app.services import order_service

from evaluation.agent.dataset import DEFAULT_DATASET_PATH
from evaluation.agent.runner import run_evaluation
from evaluation.agent.safety import EvaluationEnvironmentError
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal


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


async def _create_order(tenant_id, user_id, *, order_no: str = "SO-EVAL-1"):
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
    order = await _create_order(test_tenant["id"], test_user["id"], order_no="SO-EVAL-2")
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
    order = await _create_order(test_tenant["id"], test_user["id"], order_no="SO-EVAL-3")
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

    order = await _create_order(test_tenant["id"], test_user["id"], order_no="SO-EVAL-5")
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
# 真实链路：RBAC 不能被评估绕过
# ---------------------------------------------------------------------------

async def test_real_chain_permission_denied_is_not_task_completion(
    test_tenant, test_user, postgres_checkpointer, tmp_path
):
    """撤掉 order:read 后，工具必须返回 permission_denied，任务不得算完成。"""

    order = await _create_order(test_tenant["id"], test_user["id"], order_no="SO-EVAL-4")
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
