"""评测报告：结构化汇总 + 逐样本明细，落盘为 JSON 与 CSV。

报告是对外的交付物，因此：

- 元信息写清数据版本、模型、检索参数与生成引擎，Fake LLM 运行也如实标注；
- 指标带分子分母，失败样本单独计数，不会被悄悄排除；
- 文件名带时间戳与唯一 run ID，任何一次评测都不会覆盖历史报告。
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence
from uuid import UUID

from evaluation.rag.metrics import CaseEvaluation, rule_coverage, summarize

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
    "failure_category",
    "failure_error_type",
    "failure_reason",
)


def _joined(values: Sequence[str]) -> str:
    return ";".join(values)


def case_detail(evaluation: CaseEvaluation, *, include_sensitive: bool = False) -> dict:
    """单条样本的明细。

    ``include_sensitive=False``（默认）是安全口径：不写模型答案原文、
    不写引用片段与内部 chunk id，只保留可复算的指标、文档标题与耗时。
    """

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
        # 答案原文默认不落公开报告，内部排查时用 --include-sensitive 显式开启。
        "actual_answer": (generation.answer if generation else None)
        if include_sensitive
        else None,
        "expected_documents": list(case.evidence_documents),
        "evidence_keywords": list(case.evidence_keywords),
        "retrieved_documents": list(retrieval.documents) if retrieval else [],
        "retrieval_scores": [round(score, 4) for score in retrieval.scores]
        if retrieval
        else [],
        "cited_documents": list(evaluation.citation_documents),
        "citation_count": len(evaluation.citations),
        "invalid_citation_count": sum(
            1 for citation in evaluation.citations if not citation.valid
        ),
        "cited_chunks": [citation.chunk_id for citation in evaluation.citations]
        if include_sensitive
        else None,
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
            "fact_correctness": evaluation.fact_correctness,
            "numeric_conflicts": list(evaluation.numeric_conflicts),
            "answer_correct": evaluation.answer_correct,
            "needs_review": evaluation.needs_review,
        },
        "latency": {
            "retrieval_ms": round(retrieval.latency_ms, 2) if retrieval else None,
            "generation_ms": round(generation.latency_ms, 2) if generation else None,
            "total_ms": round(evaluation.total_latency_ms, 2),
        },
        "status": evaluation.status,
        "result": _result(evaluation),
        # 默认只写稳定失败分类与异常类型；完整异常消息可能带 UUID、库地址、
        # 密钥或用户输入，只在显式 --include-sensitive 的本地敏感报告里保留。
        "failure_category": evaluation.failure_category,
        "failure_error_type": evaluation.failure_error_type,
        "failure_reason": (
            evaluation.failure_reason if include_sensitive else None
        ),
        "rule_coverage": rule_coverage(case),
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
    include_sensitive: bool = False,
) -> dict:
    """组装完整报告：元信息 + 各阶段指标 + 逐样本明细。

    默认走安全口径：对外报告用不可逆引用代替 tenant_id / user_id，
    不含答案原文与引用片段。
    """

    cases = [case_detail(item, include_sensitive=include_sensitive) for item in evaluations]
    return {
        "meta": {
            "evaluation_run_id": str(run_id),
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "dataset_path": dataset_path,
            "dataset_version": f"rag-baseline-v1:{dataset_digest[:16]}",
            "dataset_hash": dataset_digest,
            # 默认不暴露真实身份，只保留可对照的不可逆引用。
            **(
                {"tenant_id": str(tenant_id), "user_id": str(user_id)}
                if include_sensitive
                else {
                    "tenant_ref": _identity_ref(tenant_id),
                    "user_ref": _identity_ref(user_id),
                }
            ),
            "top_k": top_k,
            "score_threshold": score_threshold,
            "embedding_model": _embedding_model(),
            "chunk_config": _chunk_config(),
            "mode": mode,
            "generation": generation_meta,
            "judge": judge_meta,
            # 未接入 LLM Judge 时必须显式声明：规则判定通过 ≠ 语义验证通过。
            "semantic_judge_enabled": bool(
                judge_meta and judge_meta.get("enabled")
            ),
            "git_commit": git_commit,
            "privacy": {
                "include_sensitive": include_sensitive,
                "redacted": [] if include_sensitive else [
                    "tenant_id",
                    "user_id",
                    "actual_answer",
                    "cited_chunks",
                    "citation_excerpt",
                    "failure_reason",
                ],
                "note": (
                    "本地敏感产物，禁止提交到 Git，禁止对外分享"
                    if include_sensitive
                    else "安全口径报告：不含租户身份、答案原文、引用片段与异常原文"
                ),
            },
        },
        "summary": summarize(evaluations, top_k=top_k, mode=mode),
        "cases": cases,
    }


def _identity_ref(value: UUID) -> str:
    """把租户/用户 ID 变成不可逆短引用，仍可用于对照同一次评测。"""

    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return f"sha256:{digest[:12]}"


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
                    "failure_category": item["failure_category"] or "",
                    "failure_error_type": item["failure_error_type"] or "",
                    # 与 JSON 同一脱敏规则：默认模式下为空字符串。
                    "failure_reason": item["failure_reason"] or "",
                }
            )
    return json_path, csv_path


def print_summary(report: dict, json_path: Path, csv_path: Path) -> None:
    """命令行摘要：先给出整体结论与失败样本，再提示报告路径。"""

    summary = report["summary"]
    counts = summary["counts"]
    end_to_end = summary["end_to_end"]
    generation = summary["generation"]
    coverage = summary["rule_coverage"]
    lines = [
        f"样本 {counts['cases']} 条：完成 {counts['succeeded']}，失败 {counts['failed']}",
        f"端到端 success={_fmt(end_to_end['success_rate'])} "
        f"correct={_fmt(end_to_end['correct_rate'])}",
        f"检索 success={_fmt(summary['retrieval']['success_rate'])} "
        f"recall@5={_fmt(summary['retrieval']['recall@5'])} "
        f"mrr={_fmt(summary['retrieval']['mrr'])}",
        f"生成 success={_fmt(generation['success_rate'])} "
        f"规则判定通过率={_fmt(generation['rule_based_answer_pass_rate'])} "
        f"abstention={_fmt(generation['abstention_accuracy'])}",
        f"引用 accuracy={_fmt(summary['citation']['citation_document_accuracy'])} "
        f"invalid={_fmt(summary['citation']['invalid_citation_rate'])}",
    ]
    if coverage["answer_judged_cases"]:
        # 规则判定不是语义核验：未接 Judge、未人工审核时必须看得见。
        lines.append(
            f"判定器=确定性规则 semantic_judge_enabled={coverage['semantic_judge_enabled']} "
            f"需人工复核 {coverage['needs_review']}/{coverage['answer_judged_cases']}"
            f"（已人工审核 {coverage['human_reviewed']}）"
        )
    else:
        lines.append("本次只跑了检索，没有答案判定结论，请勿据此评价生成质量")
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
