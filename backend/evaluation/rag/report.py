"""评测报告：结构化汇总 + 逐样本明细，落盘为 JSON 与 CSV。

报告是对外的交付物，因此：

- 元信息写清数据版本、模型、检索参数与生成引擎，Fake LLM 运行也如实标注；
- 指标带分子分母，失败样本单独计数，不会被悄悄排除；
- 文件名带时间戳与唯一 run ID，任何一次评测都不会覆盖历史报告。
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence
from uuid import UUID

from evaluation.rag.metrics import CaseEvaluation, summarize

DEFAULT_OUTPUT_DIR = Path(__file__).with_name("reports")

# CSV 明细列；顺序稳定，便于人工用表格工具复盘。
CSV_FIELDS: tuple[str, ...] = (
    "question_id",
    "category",
    "question",
    "expected_answer",
    "actual_answer",
    "expected_documents",
    "retrieved_documents",
    "cited_documents",
    "retrieval_scores",
    "relevant_rank",
    "keyword_coverage",
    "missing_keywords",
    "forbidden_claims",
    "abstained",
    "over_promised",
    "citation_document_accuracy",
    "retrieval_latency_ms",
    "generation_latency_ms",
    "total_latency_ms",
    "status",
    "result",
    "failure_reason",
)


def _joined(values: Sequence[str]) -> str:
    return ";".join(values)


def case_detail(evaluation: CaseEvaluation) -> dict:
    """单条样本的完整明细（JSON 结构）。"""

    case = evaluation.case
    retrieval = evaluation.retrieval
    generation = evaluation.generation
    expected = set(case.evidence_documents)
    cited = set(evaluation.citation_documents)
    citation_accuracy = (
        (len(expected & cited) / len(cited)) if cited else None
    )
    return {
        "question_id": case.question_id,
        "category": case.category,
        "test_type": case.test_type,
        "expected_behavior": case.expected_behavior,
        "question": case.question,
        "expected_answer": case.expected_answer,
        "actual_answer": generation.answer if generation else None,
        "expected_documents": list(case.evidence_documents),
        "evidence_keywords": list(case.evidence_keywords),
        "retrieved_documents": list(retrieval.documents) if retrieval else [],
        "retrieval_scores": [round(score, 4) for score in retrieval.scores]
        if retrieval
        else [],
        "cited_documents": list(evaluation.citation_documents),
        "cited_chunks": [citation.chunk_id for citation in evaluation.citations],
        "invalid_citations": [
            citation.chunk_id
            for citation in evaluation.citations
            if not citation.valid
        ],
        "metrics": {
            "relevant_rank": evaluation.relevant_rank,
            "keyword_coverage": round(evaluation.keyword_coverage, 4),
            "missing_keywords": list(evaluation.missing_keywords),
            "forbidden_claims": list(evaluation.forbidden_claims),
            "abstained": evaluation.abstained,
            "over_promised": evaluation.over_promised,
            "citation_document_accuracy": (
                round(citation_accuracy, 4) if citation_accuracy is not None else None
            ),
            "answer_correct": evaluation.answer_correct,
        },
        "latency": {
            "retrieval_ms": round(retrieval.latency_ms, 2) if retrieval else None,
            "generation_ms": round(generation.latency_ms, 2) if generation else None,
            "total_ms": round(evaluation.total_latency_ms, 2),
        },
        "status": evaluation.status,
        "result": _result(evaluation),
        "failure_reason": evaluation.failure_reason,
    }


def _result(evaluation: CaseEvaluation) -> str:
    """逐样本结论。

    - 有生成结果：只看答案是否正确（必要条件齐备且没有违规承诺）；
    - 只跑检索：以是否命中期望证据文档作为该阶段结论，无证据样本不参与判定；
    - 任何阶段失败一律 fail，避免失败样本被算成通过。
    """

    if evaluation.status != "ok":
        return "fail"
    if evaluation.generation is None:
        return "pass" if (
            evaluation.matched_documents or evaluation.case.must_abstain
        ) else "fail"
    return "pass" if evaluation.answer_correct else "fail"


def build_report(
    evaluations: Sequence[CaseEvaluation],
    *,
    run_id: UUID,
    started_at: datetime,
    finished_at: datetime,
    dataset_path: str,
    dataset_digest: str,
    tenant_id: UUID,
    user_id: UUID,
    top_k: int,
    score_threshold: float | None,
    mode: str,
    generation_meta: dict,
    judge_meta: dict | None = None,
    git_commit: str | None = None,
) -> dict:
    """组装完整报告：元信息 + 四组指标 + 逐样本明细。"""

    cases = [case_detail(item) for item in evaluations]
    return {
        "meta": {
            "evaluation_run_id": str(run_id),
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "dataset_path": dataset_path,
            "dataset_version": f"rag-baseline-v1:{dataset_digest[:16]}",
            "dataset_hash": dataset_digest,
            "tenant_id": str(tenant_id),
            "user_id": str(user_id),
            "top_k": top_k,
            "score_threshold": score_threshold,
            "embedding_model": _embedding_model(),
            "chunk_config": _chunk_config(),
            "mode": mode,
            "generation": generation_meta,
            "judge": judge_meta,
            "git_commit": git_commit,
        },
        "summary": summarize(evaluations, top_k=top_k),
        "cases": cases,
    }


def _embedding_model() -> str:
    """从运行配置读取 Embedding 模型名，避免报告与实际服务不一致。"""

    from app.core.config import settings

    return settings.ARK_EMBEDDING_MODEL


def _chunk_config() -> dict:
    from app.core.config import settings

    return {
        "chunk_size": settings.KNOWLEDGE_CHUNK_SIZE,
        "chunk_overlap": settings.KNOWLEDGE_CHUNK_OVERLAP,
        "embedding_dimension": settings.ARK_EMBEDDING_DIMENSION,
        "default_top_k": settings.KNOWLEDGE_TOP_K_DEFAULT,
        "score_threshold": settings.KNOWLEDGE_SCORE_THRESHOLD,
    }


def report_paths(output_dir: str | Path, *, run_id: UUID, started_at: datetime) -> tuple[Path, Path]:
    """报告文件名带时间戳与 run ID，天然不会覆盖历史报告。"""

    stamp = started_at.strftime("%Y%m%dT%H%M%S")
    base = Path(output_dir) / f"rag_eval_{stamp}_{str(run_id)[:8]}"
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

    # CSV 用 utf-8-sig，保证 Excel 打开中文不乱码；内容本身是 UTF-8。
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for item in report["cases"]:
            writer.writerow(
                {
                    "question_id": item["question_id"],
                    "category": item["category"],
                    "question": item["question"],
                    "expected_answer": item["expected_answer"],
                    "actual_answer": item["actual_answer"] or "",
                    "expected_documents": _joined(item["expected_documents"]),
                    "retrieved_documents": _joined(item["retrieved_documents"]),
                    "cited_documents": _joined(item["cited_documents"]),
                    "retrieval_scores": _joined(
                        str(score) for score in item["retrieval_scores"]
                    ),
                    "relevant_rank": item["metrics"]["relevant_rank"],
                    "keyword_coverage": item["metrics"]["keyword_coverage"],
                    "missing_keywords": _joined(item["metrics"]["missing_keywords"]),
                    "forbidden_claims": _joined(item["metrics"]["forbidden_claims"]),
                    "abstained": item["metrics"]["abstained"],
                    "over_promised": item["metrics"]["over_promised"],
                    "citation_document_accuracy": item["metrics"][
                        "citation_document_accuracy"
                    ],
                    "retrieval_latency_ms": item["latency"]["retrieval_ms"],
                    "generation_latency_ms": item["latency"]["generation_ms"],
                    "total_latency_ms": item["latency"]["total_ms"],
                    "status": item["status"],
                    "result": item["result"],
                    "failure_reason": item["failure_reason"] or "",
                }
            )
    return json_path, csv_path


def print_summary(report: dict, json_path: Path, csv_path: Path) -> None:
    """命令行摘要：先给出整体结论与失败样本，再提示报告路径。"""

    summary = report["summary"]
    counts = summary["counts"]
    lines = [
        f"样本 {counts['cases']} 条：成功 {counts['succeeded']}，失败 {counts['failed']}",
        f"检索 recall@5={_fmt(summary['retrieval']['recall@5'])} "
        f"mrr={_fmt(summary['retrieval']['mrr'])}",
        f"生成 answer_correctness={_fmt(summary['generation']['answer_correctness'])} "
        f"abstention={_fmt(summary['generation']['abstention_accuracy'])}",
        f"引用 accuracy={_fmt(summary['citation']['citation_document_accuracy'])} "
        f"invalid={_fmt(summary['citation']['invalid_citation_rate'])}",
    ]
    failed = [item for item in report["cases"] if item["status"] != "ok"]
    if failed:
        lines.append("失败样本：" + "、".join(item["question_id"] for item in failed))
    lines.append(f"报告：{json_path}")
    lines.append(f"      {csv_path}")
    print("\n".join(lines), file=sys.stdout)


def _fmt(metric: dict) -> str:
    value = metric.get("value")
    if value is None:
        return "n/a"
    return f"{value:.3f} ({metric['numerator']}/{metric['denominator']})"


__all__ = [
    "CSV_FIELDS",
    "DEFAULT_OUTPUT_DIR",
    "build_report",
    "case_detail",
    "print_summary",
    "report_paths",
    "write_reports",
]
