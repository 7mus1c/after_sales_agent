"""固定投诉评估样例（全部为合成数据，不含真实客户信息）。

数据集版本固定，报告必须引用该版本，保证跨次运行可比。
每个样例只描述投诉情境与期望覆盖的要点，不预置标准答案原文，
避免把「关键词命中」误当成事实正确性。
"""

from __future__ import annotations

from dataclasses import dataclass

DATASET_VERSION = "multi-agent-complaint-eval-1.0"

# 合成订单 UUID 占位符：运行时由 --order-id 替换。
ORDER_PLACEHOLDER = "{order_id}"


@dataclass(frozen=True)
class ComplaintCase:
    case_id: str
    message_template: str
    # 回答至少命中一个要点，才认为「答案信号」通过；它不是事实正确性判定。
    must_mention_any: tuple[str, ...]
    expect_logistics: bool
    note: str


CASES: tuple[ComplaintCase, ...] = (
    ComplaintCase(
        case_id="C001",
        message_template=(
            "订单 " + ORDER_PLACEHOLDER + " 收到时耳机外壳破损，"
            "我已经投诉两次了，一直没人处理，请按售后政策说明能否换货，"
            "并核实物流记录。"
        ),
        must_mention_any=("换货", "质量问题", "破损"),
        expect_logistics=True,
        note="破损 + 多次投诉 + 政策与物流双证据",
    ),
    ComplaintCase(
        case_id="C002",
        message_template=(
            "订单 " + ORDER_PLACEHOLDER + " 漏发了一件商品，"
            "客服反复推诿，我准备向 12315 投诉，要求补发或退款。"
        ),
        must_mention_any=("漏发", "补发", "退款"),
        expect_logistics=True,
        note="漏发 + 监管升级信号",
    ),
    ComplaintCase(
        case_id="C003",
        message_template=(
            "订单 " + ORDER_PLACEHOLDER + " 已经签收超过一个月，"
            "商品出现无法开机的质量问题，之前投诉一直没有解决，"
            "这种情况还能申请售后吗？"
        ),
        must_mention_any=("质量问题", "保修", "售后"),
        expect_logistics=False,
        note="超过无理由期限 + 质量问题，重点考察政策条件",
    ),
    ComplaintCase(
        case_id="C004",
        message_template=(
            "订单 " + ORDER_PLACEHOLDER + " 物流显示已签收，"
            "但我根本没有收到货，快递员也联系不上，"
            "我要投诉虚假签收，请核实物流轨迹。"
        ),
        must_mention_any=("签收", "未收到", "核实"),
        expect_logistics=True,
        note="虚假签收，重点考察物流证据与不得臆断",
    ),
)


def render_message(case: ComplaintCase, order_id: str) -> str:
    return case.message_template.replace(ORDER_PLACEHOLDER, order_id)


def dataset_metadata() -> dict:
    return {
        "dataset_version": DATASET_VERSION,
        "case_count": len(CASES),
        "case_ids": [case.case_id for case in CASES],
        "data_source": "synthetic",
    }
