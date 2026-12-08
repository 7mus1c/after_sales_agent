"""RAG 评测数据集：CSV 加载、字段校验与规范化。

数据集是评测的唯一事实来源。本模块只做「如实读取并解释标注」，不改写任何
标注内容：多值字段按分号拆成集合，无证据标记统一规范化，任何不合规的行都
抛 ``DatasetError`` 并带上行号、question_id 与字段名，避免带着脏数据跑评测。
"""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from pathlib import Path

# CSV 必须包含的列；缺任何一列都视为数据集损坏。
REQUIRED_FIELDS: tuple[str, ...] = (
    "question_id",
    "category",
    "question",
    "expected_answer",
    "evidence_document",
    "evidence_keywords",
    "expected_behavior",
    "test_type",
)

# 多值字段（证据文档、证据关键词）的分隔符，中英文分号都接受。
MULTI_VALUE_SEPARATORS = (";", "；")

# 「无证据」的等价写法，统一规范化为空集合。
NO_EVIDENCE_MARKERS = frozenset({"", "无", "None", "none", "N/A", "n/a", "null", "-", "—"})

# 允许的预期行为与测试类型。扩展时必须在这里显式注册，避免脏数据悄悄进基准集。
ALLOWED_EXPECTED_BEHAVIORS = frozenset(
    {
        "可回答",
        "可回答但需条件限定",
        "必须拒答/说明无依据",
    }
)
ALLOWED_TEST_TYPES = frozenset(
    {
        "事实检索",
        "条件判断",
        "精确时限",
        "跨文档综合",
        "精确事实",
        "规则+流程",
        "时限+例外",
        "流程约束",
        "异常升级",
        "否定性规则",
        "操作指引",
        "防止过度承诺",
        "无答案",
        "冲突/条件综合",
        "异常处理",
    }
)

# 第一版正式基准集固定 18 条：Q001–Q018。缺一条或多一条都要报错。
EXPECTED_QUESTION_IDS: tuple[str, ...] = tuple(f"Q{index:03d}" for index in range(1, 19))

DEFAULT_DATASET_PATH = Path(__file__).with_name("dataset.csv")


class DatasetError(ValueError):
    """数据集不合规：错误信息必须能定位到具体 question_id 与字段。"""


@dataclass(frozen=True)
class EvalCase:
    """一条评测样本。evidence_documents 为空元组表示「无已知证据文档」。"""

    question_id: str
    category: str
    question: str
    expected_answer: str
    evidence_documents: tuple[str, ...]
    evidence_keywords: tuple[str, ...]
    expected_behavior: str
    test_type: str

    @property
    def is_no_evidence(self) -> bool:
        """标注里没有已知证据文档；不代表检索结果必须为空。"""

        return not self.evidence_documents

    @property
    def must_abstain(self) -> bool:
        """预期行为是拒答/说明无依据。"""

        return self.expected_behavior == "必须拒答/说明无依据"


def split_multi_value(value: str | None) -> tuple[str, ...]:
    """把分号分隔的多值字段拆成去空白的元组，保持原始顺序。"""

    if value is None:
        return ()
    text = value.strip()
    if text in NO_EVIDENCE_MARKERS:
        return ()
    # 先把中文分号统一成英文分号，再按统一分隔符切分。
    for separator in MULTI_VALUE_SEPARATORS[1:]:
        text = text.replace(separator, MULTI_VALUE_SEPARATORS[0])
    return tuple(part.strip() for part in text.split(MULTI_VALUE_SEPARATORS[0]) if part.strip())


def normalize_evidence_documents(value: str | None) -> tuple[str, ...]:
    """规范证据文档：``无``/空值都视为没有已知证据文档。"""

    text = (value or "").strip()
    if text in NO_EVIDENCE_MARKERS:
        return ()
    return split_multi_value(text)


def _row_error(row_number: int, question_id: str | None, message: str) -> DatasetError:
    label = question_id or "未知 question_id"
    return DatasetError(f"数据集第 {row_number} 行（{label}）：{message}")


def _require_text(
    row: dict[str, str], field: str, row_number: int, question_id: str | None
) -> str:
    value = (row.get(field) or "").strip()
    if not value:
        raise _row_error(row_number, question_id, f"字段 {field} 不能为空")
    return value


def load_dataset(
    path: str | Path | None = None,
    *,
    expected_question_ids: tuple[str, ...] = EXPECTED_QUESTION_IDS,
) -> list[EvalCase]:
    """加载并校验评测数据集。

    - 列必须齐全，多余列忽略；
    - question_id 必须唯一，且与 ``expected_question_ids`` 完全一致；
    - question/expected_answer 等必填字段不能为空；
    - expected_behavior/test_type 只能取注册表中的值；
    - 多值字段按分号拆分，「无」统一规范化为空集合。
    """

    dataset_path = Path(path) if path is not None else DEFAULT_DATASET_PATH
    if not dataset_path.is_file():
        raise DatasetError(f"数据集文件不存在：{dataset_path}")

    # utf-8-sig 兼容带 BOM 的 CSV，避免第一列列名带上不可见字符。
    with dataset_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        missing = [field for field in REQUIRED_FIELDS if field not in header]
        if missing:
            raise DatasetError(
                f"数据集缺少必需字段：{', '.join(missing)}（文件：{dataset_path}）"
            )
        rows = list(reader)

    if not rows:
        raise DatasetError(f"数据集没有任何样本：{dataset_path}")

    cases: list[EvalCase] = []
    seen_ids: set[str] = set()
    for index, row in enumerate(rows, start=2):  # 第 1 行是表头
        question_id = (row.get("question_id") or "").strip()
        if not question_id:
            raise _row_error(index, None, "字段 question_id 不能为空")
        if question_id in seen_ids:
            raise _row_error(index, question_id, "question_id 重复")
        seen_ids.add(question_id)

        category = _require_text(row, "category", index, question_id)
        question = _require_text(row, "question", index, question_id)
        expected_answer = _require_text(row, "expected_answer", index, question_id)
        expected_behavior = _require_text(row, "expected_behavior", index, question_id)
        test_type = _require_text(row, "test_type", index, question_id)

        if expected_behavior not in ALLOWED_EXPECTED_BEHAVIORS:
            raise _row_error(
                index,
                question_id,
                f"字段 expected_behavior 取值非法：{expected_behavior}",
            )
        if test_type not in ALLOWED_TEST_TYPES:
            raise _row_error(
                index, question_id, f"字段 test_type 取值非法：{test_type}"
            )

        evidence_documents = normalize_evidence_documents(row.get("evidence_document"))
        # 注意：Q015 这类样本会关联 FAQ 文档但资料里没有答案，所以
        # 「必须拒答」与「有证据文档」并不矛盾，这里不做互斥校验。

        cases.append(
            EvalCase(
                question_id=question_id,
                category=category,
                question=question,
                expected_answer=expected_answer,
                evidence_documents=evidence_documents,
                evidence_keywords=split_multi_value(row.get("evidence_keywords")),
                expected_behavior=expected_behavior,
                test_type=test_type,
            )
        )

    actual_ids = tuple(case.question_id for case in cases)
    if set(actual_ids) != set(expected_question_ids):
        missing_ids = sorted(set(expected_question_ids) - set(actual_ids))
        extra_ids = sorted(set(actual_ids) - set(expected_question_ids))
        raise DatasetError(
            "数据集 question_id 与基准集不一致："
            f"缺少 {missing_ids or '无'}，多余 {extra_ids or '无'}"
        )

    return cases


def dataset_hash(path: str | Path | None = None) -> str:
    """数据集的稳定指纹，写进报告用于复现同一次评测。"""

    dataset_path = Path(path) if path is not None else DEFAULT_DATASET_PATH
    return hashlib.sha256(dataset_path.read_bytes()).hexdigest()


__all__ = [
    "ALLOWED_EXPECTED_BEHAVIORS",
    "ALLOWED_TEST_TYPES",
    "DEFAULT_DATASET_PATH",
    "EXPECTED_QUESTION_IDS",
    "DatasetError",
    "EvalCase",
    "dataset_hash",
    "load_dataset",
    "normalize_evidence_documents",
    "split_multi_value",
]
